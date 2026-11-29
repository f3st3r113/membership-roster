"""Send DocuSeal forms to a member through the DocuSeal REST API (https://www.docuseal.com/docs/api).

The API key comes from the environment (DOCUSEAL_API_KEY); the server address and the templates come from config.yaml.
A template can be given as its share link (https://forms.example.org/d/AbCdEf), the bare slug (AbCdEf) or its number.
Only the standard library is used.
"""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 30
_cache = {}  # (server, template ref) -> template dict


class DocuSealError(Exception):
    """Something the user can act on (bad key, template not found, DocuSeal not reachable)."""


def _get(cfg, key, default=None):
    return cfg.get(key, default) if isinstance(cfg, dict) else getattr(cfg, key, default)


def api_key():
    return os.environ.get("DOCUSEAL_API_KEY", "").strip()


def is_configured(cfg):
    return bool(_get(cfg, "docuseal_url") and _get(cfg, "docuseal_templates") and api_key())


def _ref(value):
    """'https://host/d/AbCdEf' -> 'AbCdEf'; '12' -> 12 (an id); 'AbCdEf' -> 'AbCdEf'."""
    s = str(value).strip().rstrip("/")
    if re.fullmatch(r"\d+", s):
        return int(s)
    return urllib.parse.urlparse(s).path.rstrip("/").rsplit("/", 1)[-1] if "://" in s else s


def _call(cfg, method, path, body=None, timeout=TIMEOUT):
    base = str(_get(cfg, "docuseal_url")).rstrip("/")
    if not base.endswith("/api"):
        base += "/api"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"X-Auth-Token": api_key(), "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise DocuSealError(f"Could not reach DocuSeal at {base} ({getattr(e, 'reason', e)}).")
    try:
        payload = json.loads(raw) if raw else None
    except ValueError:
        payload = None
    if status in (401, 403):
        raise DocuSealError("DocuSeal rejected the API key (check DOCUSEAL_API_KEY).")
    return status, payload


def _err(payload):
    if isinstance(payload, dict):
        return str(payload.get("error") or payload.get("message") or "")[:300]
    return ""


def _template(cfg, ref):
    """Template (id, name, signer role) for a link / slug / id."""
    server = str(_get(cfg, "docuseal_url"))
    key = (server, ref)
    if key in _cache:
        return _cache[key]
    if isinstance(ref, int):
        status, p = _call(cfg, "GET", f"/templates/{ref}")
        item = p if status == 200 else None
    else:
        status, p = _call(cfg, "GET", f"/templates?slug={urllib.parse.quote(ref)}&limit=1")
        rows = (p or {}).get("data") if isinstance(p, dict) else None
        item = rows[0] if status == 200 and rows else None
    if not item:
        raise DocuSealError(f"DocuSeal template '{ref}' was not found ({status}). {_err(p)}")
    submitters = item.get("submitters")
    if not submitters:
        status, full = _call(cfg, "GET", f"/templates/{item['id']}")
        submitters = (full or {}).get("submitters") if status == 200 and isinstance(full, dict) else None
    role = (submitters or [{}])[0].get("name") or "First Party"
    _cache[key] = {"id": item["id"], "name": item.get("name") or str(ref), "role": role}
    return _cache[key]


def send_forms(cfg, name, email):
    """E-mail every configured template to the member for signing. Returns a list of
    (template name, ok, text, submission id or None); one failing template doesn't stop the others."""
    out = []
    for ref in (_ref(r) for r in _get(cfg, "docuseal_templates")):
        label = str(ref)
        try:
            t = _template(cfg, ref)
            label = t["name"]
            submitter = {"role": t["role"], "email": email}
            if name:
                submitter["name"] = name
            status, p = _call(cfg, "POST", "/submissions",
                              {"template_id": t["id"], "send_email": True, "submitters": [submitter]})
            if status not in (200, 201):
                raise DocuSealError(f"DocuSeal could not send it ({status}). {_err(p)}")
            out.append((label, True, "sent", _submission_id(p)))
        except DocuSealError as exc:
            out.append((label, False, str(exc), None))
    return out


def _submission_id(payload):
    """The create-submission answer is a list of submitters (older versions) or one submission object."""
    try:
        if isinstance(payload, list) and payload:
            return int(payload[0]["submission_id"])
        if isinstance(payload, dict):
            if "submission_id" in payload:
                return int(payload["submission_id"])
            if payload.get("submitters"):
                return int(payload["submitters"][0]["submission_id"])
            return int(payload["id"])
    except (KeyError, TypeError, ValueError, IndexError):
        pass
    return None


def submission_status(cfg, submission_id):
    """('pending' | 'completed' | 'declined' | 'expired', completed_at ISO text or ''). Raises DocuSealError."""
    status, p = _call(cfg, "GET", f"/submissions/{int(submission_id)}", timeout=8)
    if status == 404:
        return "missing", ""
    if status != 200 or not isinstance(p, dict):
        raise DocuSealError(f"DocuSeal status check failed ({status}). {_err(p)}")
    subs = p.get("submitters") or [{}]
    state = str(p.get("status") or "").lower()
    if state not in ("completed", "declined", "expired"):
        if p.get("archived_at"):
            state = "expired"
        elif any(str(x.get("status", "")).lower() == "declined" for x in subs):
            state = "declined"
        elif subs and all(str(x.get("status", "")).lower() == "completed" for x in subs):
            state = "completed"
        else:
            state = "pending"
    done = p.get("completed_at") or max((x.get("completed_at") or "" for x in subs), default="")
    return state, done
