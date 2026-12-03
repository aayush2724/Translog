"""Run on the trusted provisioning host after owner consent. Reads Gmail IDs only."""
import argparse
import json
import runpy
import sys
from pathlib import Path

import httpx


def list_ids(client, token, query):
    params = {"q": query, "maxResults": 500, "fields": "messages/id,nextPageToken"}
    ids = set()
    pages = set()
    while True:
        response = client.get("https://gmail.googleapis.com/gmail/v1/users/me/messages",
                              params=params, headers={"Authorization": "Bearer " + token})
        response.raise_for_status()
        body = response.json()
        ids.update(item["id"] for item in body.get("messages", []))
        page = body.get("nextPageToken")
        if not page:
            return ids
        if page in pages:
            raise ValueError("pagination")
        pages.add(page)
        params["pageToken"] = page


def verify(client, token, query, expected):
    # Run against the same time-bounded mailbox window. Concurrent inbox changes
    # cause verification to fail closed; the operator can repeat the read.
    from time import time
    frozen = " before:" + str(int(time()))
    original = list_ids(client, token, "in:inbox" + frozen)
    kept = list_ids(client, token, query + frozen)
    if original - kept != expected or kept - original or not kept:
        raise ValueError("unexpected difference or empty control set")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--directory", type=Path, required=True)
    ap.add_argument("--provisioner", type=Path, required=True)
    ap.add_argument("--inventory", type=Path, required=True)
    ap.add_argument("--slot", choices=("e", "f", "g"), required=True)
    a = ap.parse_args()
    p = runpy.run_path(str(a.provisioner))
    read = p["read_private"]
    client_config = json.loads(read(a.directory / "client.json"))["web"]
    address = json.loads(read(a.directory / "slots.json"))[a.slot]["address"].strip().lower()
    inv = json.loads(read(a.inventory))
    expected = set(inv["verify_excluded_gmail_ids"][a.slot])
    if len(expected) != {"e":28, "f":12, "g":19}[a.slot]:
        raise ValueError("source inventory")
    store = p["EncryptedFileCredentialStore"](a.directory / "credentials",
                                              p["key_ring_from"](read(a.directory / "key")))
    credential = store.load(a.slot)
    if credential is None or credential.address != address or credential.scopes != p["READONLY"]:
        raise ValueError("stored identity")
    with httpx.Client(timeout=20, trust_env=False) as client:
        resp = client.post(p["GOOGLE_TOKEN_URL"], data={
            "grant_type":"refresh_token", "refresh_token":credential.refresh_token,
            "client_id":client_config["client_id"], "client_secret":client_config["client_secret"]})
        resp.raise_for_status()
        data = resp.json()
        if set(data["scope"].split()) != p["READONLY"]:
            raise ValueError("scope")
        token = data["access_token"]
        profile = client.get("https://gmail.googleapis.com/gmail/v1/users/me/profile",
                             headers={"Authorization":"Bearer " + token})
        profile.raise_for_status()
        if profile.json()["emailAddress"].strip().lower() != address:
            raise ValueError("profile identity")
        verify(client, token, inv["proposed_gmail_query"], expected)
    print(a.slot.upper(), "read-only differential passed;",len(expected),"source IDs excluded")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit("Verification stopped: " + type(exc).__name__ + ". No provider response logged.")
