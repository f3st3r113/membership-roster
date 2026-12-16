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
    status, full = _call(cfg, "GET", f"/templates/{item['id']}")
    full = full if status == 200 and isinstance(full, dict) else item
    submitters = full.get("submitters") or item.get("submitters") or [{}]
    signer = submitters[0]
    _cache[key] = {"id": item["id"], "name": item.get("name") or str(ref), "role": signer.get("name") or "First Party",
                   "signer_uuid": signer.get("uuid"), "fields": full.get("fields") or [],
                   "roles": [x.get("name") or "" for x in submitters]}
    return _cache[key]


def _norm(text):
    return "".join(ch for ch in str(text).casefold() if ch.isalnum())


_TEXT_TYPES = {"text", "cells"}
_SIMPLE = {
    "last_name": {"lastname", "last", "surname", "familyname"},
    "first_name": {"firstname", "first", "givenname"},
    "address": {"address", "streetaddress", "street", "address1", "streetaddress1", "mailingaddress",
                "homeaddress", "residenceaddress"},
    "city": {"city", "town"},
    "state": {"state", "province"},
    "zip": {"zip", "zipcode", "postalcode", "zippostalcode", "postcode"},
}
_CSZ = {"citystatezip", "citystatezipcode", "citystatepostalcode", "csz"}


def prefill_values(template, member):
    """{field name: value} for the signer's text fields whose names look like Last/First name, Address,
    City, State, Zip (or the combined 'City, State Zip' / 'Last, First'). Fields with no match are left alone."""
    last, first = (member.get("last_name") or "").strip(), (member.get("first_name") or "").strip()
    street = " ".join((member.get("address") or "").split())
    city, state, zip_ = [(member.get(k) or "").strip() for k in ("city", "state", "zip")]
    csz = " ".join(p for p in (f"{city}," if city and (state or zip_) else city, state, zip_) if p)
    plain = {"last_name": last, "first_name": first, "address": street, "city": city, "state": state, "zip": zip_}
    out = {}
    for f in template.get("fields") or []:
        name, kind = f.get("name") or "", f.get("type") or "text"
        if not name or kind not in _TEXT_TYPES:
            continue
        if f.get("submitter_uuid") and template.get("signer_uuid") and f["submitter_uuid"] != template["signer_uuid"]:
            continue
        n = _norm(name)
        value = None
        if n in _CSZ:
            value = csz
        elif "last" in n and "first" in n and "name" in n or n in {"lastfirst", "lastnamefirstname"}:
            value = ", ".join(p for p in (last, first) if p) if n.index("last") < n.index("first") else \
                " ".join(p for p in (first, last) if p)
        else:
            for key, names in _SIMPLE.items():
                if n in names:
                    value = plain[key]
                    break
        if value:
            out[name] = value
    return out


def list_templates(cfg):
    """[{ref, name}] for each configured template (the name falls back to the reference if DocuSeal can't be asked)."""
    out = []
    for raw in _get(cfg, "docuseal_templates"):
        ref = _ref(raw)
        try:
            name = _template(cfg, ref)["name"]
        except DocuSealError:
            name = str(raw)
        out.append({"ref": str(ref), "name": name})
    return out


def send_forms(cfg, name, email, member=None, only=None):
    """E-mail every configured template to the member for signing. Returns a list of
    (template name, ok, text, submission id or None, signers [{role, status}]); one failing template doesn't stop the others.
    `only` (a collection of template references from list_templates) limits which ones are sent."""
    out = []
    for ref in (_ref(r) for r in _get(cfg, "docuseal_templates")):
        if only is not None and str(ref) not in only:
            continue
        label = str(ref)
        try:
            t = _template(cfg, ref)
            label = t["name"]
            submitter = {"role": t["role"], "email": email}
            extra = []
            known = {str(k).casefold(): v for k, v in (_get(cfg, "docuseal_signers") or {}).items()}
            for role in t["roles"][1:]:  # more signers: they get the form after the member (order preserved)
                if role.casefold() not in known:
                    raise DocuSealError(f"{label} also needs a signer for '{role}'. Add it under docuseal_signers "
                                        "in config.yaml (role name: e-mail address).")
                extra.append({"role": role, "email": known[role.casefold()]})
            if name:
                submitter["name"] = name
            prefilled = prefill_values(t, member or {})
            if prefilled:  # editable (readonly false): the member can correct anything before signing
                submitter["fields"] = [{"name": k, "default_value": v, "readonly": False} for k, v in prefilled.items()]
            status, p = _call(cfg, "POST", "/submissions",
                              {"template_id": t["id"], "send_email": True, "order": "preserved",
                               "submitters": [submitter] + extra})
            if status not in (200, 201):
                raise DocuSealError(f"DocuSeal could not send it ({status}). {_err(p)}")
            out.append((label, True, "sent" + (f" (pre-filled {len(prefilled)} field{'s' if len(prefilled) != 1 else ''})" if prefilled else ""),
                        _submission_id(p),
                        [{"role": t["role"], "status": "sent"}] + [{"role": x["role"], "status": "awaiting"} for x in extra]))
        except DocuSealError as exc:
            out.append((label, False, str(exc), None, []))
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


def _signer_status(x):
    """completed / declined / awaiting (not sent yet) / opened (they looked at it) / sent (e-mail sent, not opened)."""
    s = str(x.get("status") or "").lower()
    if s in ("completed", "declined", "awaiting"):
        return s
    return "opened" if s in ("opened", "viewed") or x.get("opened_at") else "sent"


def submission_status(cfg, submission_id):
    """('pending' | 'completed' | 'declined' | 'expired' | 'missing', completed_at ISO text or '',
    signers [{role, status}] with status awaiting / sent / opened / completed / declined). Raises DocuSealError."""
    status, p = _call(cfg, "GET", f"/submissions/{int(submission_id)}", timeout=8)
    if status == 404:
        return "missing", "", []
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
    signers = [{"role": x.get("role") or x.get("name") or "", "status": _signer_status(x), "id": x.get("id") or 0}
               for x in subs]
    signers.sort(key=lambda x: x["id"])  # created in signing order, so the first signer has the lowest id
    return state, done, [{"role": x["role"], "status": x["status"]} for x in signers]


MAX_DOC_BYTES = 25 * 1024 * 1024


def _download(cfg, url):
    for with_key in (False, True):  # the link normally works as it is; some setups want the API key as well
        req = urllib.request.Request(url, headers={"X-Auth-Token": api_key()} if with_key else {})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read(MAX_DOC_BYTES + 1)[:MAX_DOC_BYTES]
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and not with_key:
                continue
            raise DocuSealError(f"Could not download the signed document ({e.code}).")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise DocuSealError(f"Could not download the signed document ({getattr(e, 'reason', e)}).")
    raise DocuSealError("Could not download the signed document.")


def completed_documents(cfg, submission_id):
    """The signed documents of a finished submission: [(document name, PDF bytes)]."""
    status, p = _call(cfg, "GET", f"/submissions/{int(submission_id)}/documents", timeout=15)
    if status != 200 or not isinstance(p, dict):
        raise DocuSealError(f"Could not get the signed document list ({status}). {_err(p)}")
    out = []
    for d in p.get("documents") or []:
        if d.get("url"):
            out.append((d.get("name") or "document", _download(cfg, d["url"])))
    if not out:
        raise DocuSealError("DocuSeal returned no signed document yet.")
    return out


def attachment_files(cfg, submission_id, field_names):
    """Files the signers uploaded into the named File fields of a submission: [(field name, bytes)]. Never raises
    for a missing file (the form may simply not have one); raises DocuSealError when DocuSeal can't be asked."""
    wanted = {str(n).strip().casefold() for n in field_names or [] if str(n).strip()}
    if not wanted:
        return []
    status, p = _call(cfg, "GET", f"/submissions/{int(submission_id)}", timeout=15)
    if status != 200 or not isinstance(p, dict):
        raise DocuSealError(f"Could not read the submission ({status}). {_err(p)}")
    out = []
    for sub in p.get("submitters") or []:
        for v in sub.get("values") or []:
            if str(v.get("field") or "").strip().casefold() not in wanted:
                continue
            val = v.get("value")
            for url in (val if isinstance(val, list) else [val]):
                if isinstance(url, str) and url.startswith("http"):
                    out.append((v.get("field"), _download(cfg, url)))
    return out
