"""G1-G4 connector tests against a scripted fake cloud service (no real network).

The fake answers the documented endpoints for each service, stores what was
written, and serves it back on read-back URLs. That lets the tests prove the
request shape, the read-back check, unverifiable flags, feature switches,
credential storage and error mapping without any live account.
"""
import base64
import email
import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from jarvis_ai.connectors.base import ConnectorError
from jarvis_ai.connectors.catalog import CONNECTOR_ORDER, ConnectorRegistry
from jarvis_ai.connectors.services import SERVICES, build_services
from jarvis_ai.providers import HttpTransport, HttpResponse, RawBody

G_NEW = [s.id for s in SERVICES]

REQUIRED_ARGS = {
    "teams": {"team_id": "team1", "channel_id": "ch1"},
    "facebook": {"page_id": "page1"},
    "gdocs": {"document_id": "doc1"},
    "gsheets": {"spreadsheet_id": "ss1", "range": "Sheet1!A1:B2"},
    "jira": {"project_key": "ENG"},
}


class VoiceStub:
    def available(self):
        return False


class CloudFake(HttpTransport):
    """Scripted stand-in for the 26 services. Stateful: writes are stored and read back."""

    def __init__(self):
        self.calls = []
        self.store = {}
        self.fail = None  # optional (status, payload) override for the next call
        self.tamper = None  # optional (path_part, replacement) to prove a failed read-back

    def _out(self, payload, status=200, headers=None, raw=b""):
        text = "" if payload is None else json.dumps(payload)
        return HttpResponse(status, headers or {}, payload, text, raw=raw)

    # --- small helpers -------------------------------------------------
    def _b64(self, data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode("ascii")

    def request(self, method, url, headers=None, json_body=None, timeout=60.0):
        headers = dict(headers or {})
        self.calls.append({"method": method, "url": url, "headers": headers, "body": json_body})
        if self.fail is not None:
            status, payload = self.fail
            self.fail = None
            return self._out(payload, status=status)
        body = json_body
        raw_in = json_body.data if isinstance(json_body, RawBody) else b""
        parts = urllib.parse.urlsplit(url)
        host, path, query = parts.netloc, parts.path, urllib.parse.parse_qs(parts.query)
        m = method.upper()

        res = self._route(m, host, path, query, body, raw_in, headers)
        if res is None:
            return self._out({"error": {"message": f"unhandled fake route {m} {url}"}}, status=500)
        return res

    def _route(self, m, host, path, query, body, raw_in, headers):
        st = self.store
        tamper = self.tamper

        # ---------------- Gmail ----------------
        if host == "gmail.googleapis.com":
            if m == "GET" and path.endswith("/profile"):
                return self._out({"emailAddress": "owner@example.test", "messagesTotal": 5})
            if m == "GET" and path.endswith("/messages"):
                return self._out({"messages": [{"id": "m1", "threadId": "t1"}], "resultSizeEstimate": 1})
            if m == "GET" and path.endswith("/messages/m1"):
                return self._out({"id": "m1", "threadId": "t1", "snippet": "Hello", "payload": {
                    "mimeType": "text/plain", "headers": [{"name": "Subject", "value": "Welcome"}],
                    "body": {"data": self._b64(b"Hello from the inbox")}}})
            if m == "POST" and path.endswith("/messages/send"):
                msg = email.message_from_bytes(base64.urlsafe_b64decode(body["raw"]))
                st["gmail"] = {"id": "sent1", "subject": msg["Subject"], "to": msg["To"]}
                return self._out({"id": "sent1", "threadId": "t1"})
            if m == "GET" and path.endswith("/messages/sent1"):
                sent = st["gmail"]
                subject = "Tampered" if tamper else sent["subject"]
                return self._out({"id": "sent1", "payload": {"headers": [{"name": "Subject", "value": subject}, {"name": "To", "value": sent["to"]}]}})

        # ---------------- Google Drive ----------------
        if host == "www.googleapis.com" and path.startswith("/drive/v3"):
            if m == "GET" and path.endswith("/about"):
                return self._out({"user": {"emailAddress": "owner@example.test", "displayName": "Owner"}})
            if m == "GET" and path.endswith("/files"):
                return self._out({"files": [{"id": "fld1", "name": "Reports", "mimeType": "application/vnd.google-apps.folder"}]})
            if m == "POST" and path.endswith("/files"):
                st["drive_folder"] = {"id": "fld1", "name": body["name"]}
                return self._out(st["drive_folder"])
            if m == "GET" and path.endswith("/files/fld1"):
                return self._out(st.get("drive_folder", {"id": "fld1", "name": "Reports"}))
            if m == "GET" and path.endswith("/files/up1"):
                if query.get("alt") == ["media"]:
                    data = st["drive_file"]["data"]
                    return self._out(None, raw=data)
                return self._out({"id": "up1", "name": st["drive_file"]["name"], "size": len(st["drive_file"]["data"])})
        if host == "www.googleapis.com" and path.startswith("/upload/drive/v3/files"):
            head = raw_in.split(b"\r\n\r\n", 1)[1]
            meta_line, rest = head.split(b"\r\n", 1)
            file_bytes = rest.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
            meta = json.loads(meta_line)
            st["drive_file"] = {"name": meta["name"], "parents": meta.get("parents"), "data": file_bytes, "content_type": headers.get("Content-Type", "")}
            return self._out({"id": "up1", "name": meta["name"], "size": len(file_bytes)})

        # ---------------- Google Calendar ----------------
        if host == "www.googleapis.com" and path.startswith("/calendar/v3"):
            if m == "GET" and path.endswith("/calendars/primary"):
                return self._out({"id": "primary", "summary": "Owner calendar"})
            if m == "POST" and path.endswith("/calendars/primary/events"):
                st["event"] = {"id": "ev1", "summary": body["summary"], "start": body["start"], "end": body["end"], "attendees": body.get("attendees", []), "htmlLink": "https://calendar.google.com/event?eid=ev1"}
                return self._out(st["event"])
            if m == "GET" and path.endswith("/calendars/primary/events/ev1"):
                return self._out(st["event"])
            if m == "GET" and path.endswith("/calendars/primary/events"):
                return self._out({"items": [st.get("event", {"id": "ev1", "summary": "Standup"})]})

        # ---------------- Google Docs / Sheets ----------------
        if host == "docs.googleapis.com":
            if m == "POST" and path == "/v1/documents":
                st["doc"] = {"documentId": "doc1", "title": (body or {}).get("title") or st.get("doc", {}).get("title", ""), "text": st.get("doc", {}).get("text", "")}
                return self._out({"documentId": "doc1", "title": st["doc"]["title"]})
            if m == "POST" and path.endswith("/documents/doc1:batchUpdate"):
                st["doc"]["text"] += body["requests"][0]["insertText"]["text"]
                return self._out({"documentId": "doc1", "replies": [{}]})
            if m == "GET" and path.endswith("/documents/doc1"):
                doc = st.setdefault("doc", {"documentId": "doc1", "title": "Plan", "text": ""})
                heading = "Tampered" if tamper else doc["title"]
                return self._out({"documentId": "doc1", "title": heading, "body": {"content": [
                    {"paragraph": {"elements": [{"textRun": {"content": doc["text"]}}]}}]}})
        if host == "sheets.googleapis.com":
            if m == "POST" and path == "/v4/spreadsheets":
                st["sheet2"] = {"spreadsheetId": "ss2", "properties": {"title": body["properties"]["title"]}, "spreadsheetUrl": "https://docs.google.com/spreadsheets/d/ss2"}
                return self._out(st["sheet2"])
            if m == "GET" and path == "/v4/spreadsheets/ss2":
                return self._out(st["sheet2"])
            if m == "GET" and "/values/" in path:
                return self._out({"range": "Sheet1!A1:B2", "values": st.get("sheet_values", [])})
            if m == "PUT" and "/values/" in path:
                st["sheet_values"] = [list(r) for r in body["values"]]
                return self._out({"updatedRange": "Sheet1!A1:B2", "updatedCells": 2})
            if m == "POST" and path.endswith(":append"):
                st.setdefault("sheet_values", []).extend(body["values"])
                return self._out({"updates": {"updatedRange": "Sheet1!A1:B2", "updatedRows": 1}})

        # ---------------- Microsoft Graph (Outlook, Teams, OneDrive) ----------------
        if host == "graph.microsoft.com":
            if m == "GET" and path == "/v1.0/me":
                return self._out({"displayName": "Owner", "mail": "owner@example.test", "userPrincipalName": "owner@example.test"})
            if m == "GET" and path.endswith("/mailFolders/inbox/messages"):
                return self._out({"value": [{"id": "m1", "subject": "Invoice", "from": {"emailAddress": {"address": "billing@example.test"}}, "receivedDateTime": "2026-12-01T10:00:00Z", "bodyPreview": "Please pay"}]})
            if m == "GET" and path.endswith("/me/messages/m1"):
                return self._out({"id": "m1", "subject": "Invoice", "from": {"emailAddress": {"address": "billing@example.test"}}, "receivedDateTime": "2026-12-01T10:00:00Z", "bodyPreview": "Please pay", "body": {"contentType": "html", "content": "<p>Hello <b>there</b></p>"}})
            if m == "POST" and path.endswith("/me/sendMail"):
                st["outlook_sent"] = {"id": "om1", "subject": body["message"]["subject"], "to": body["message"]["toRecipients"][0]["emailAddress"]["address"]}
                return self._out(None, status=202)
            if m == "GET" and path.endswith("/mailFolders/sentitems/messages"):
                sent = st.get("outlook_sent")
                items = [{"id": sent["id"], "subject": sent["subject"], "toRecipients": [{"emailAddress": {"address": sent["to"]}}], "sentDateTime": "2026-12-28T10:00:00Z"}] if sent else []
                return self._out({"value": items})
            if m == "POST" and path.endswith("/me/events"):
                st["outlook_event"] = {"id": "oev1", "subject": body["subject"], "start": body["start"], "end": body["end"], "webLink": "https://outlook.office.com/calendar/oev1", "location": body.get("location", {})}
                return self._out(st["outlook_event"])
            if m == "GET" and path.endswith("/me/events/oev1"):
                return self._out(st["outlook_event"])
            if m == "GET" and path.endswith("/me/events"):
                return self._out({"value": [st.get("outlook_event", {"id": "oev1", "subject": "Sync"})]})
            if m == "GET" and path.endswith("/me/joinedTeams"):
                return self._out({"value": [{"id": "team1", "displayName": "Engineering", "description": "Build"}]})
            if m == "GET" and path.endswith("/teams/team1/channels"):
                return self._out({"value": [{"id": "ch1", "displayName": "General"}]})
            if m == "POST" and path.endswith("/teams/team1/channels/ch1/messages"):
                st["teams_msg"] = {"id": "tm1", "body": {"content": body["body"]["content"]}}
                return self._out(st["teams_msg"], status=201)
            if m == "GET" and path.endswith("/teams/team1/channels/ch1/messages/tm1"):
                return self._out(st["teams_msg"])
            if host == "graph.microsoft.com" and path == "/v1.0/me/drive":
                return self._out({"id": "drv1", "owner": {"user": {"displayName": "Owner"}}})
            if path.startswith("/v1.0/me/drive/root/children"):
                return self._out({"value": [{"id": "od0", "name": "Docs", "size": 0, "webUrl": "https://onedrive.live.com/od0", "folder": {}}]})
            if path.startswith("/v1.0/me/drive/root:/"):
                rest = path[len("/v1.0/me/drive/root:/"):]
                remote, _, tail = rest.partition(":/")
                remote = remote.strip("/")
                if tail == "content" and m == "PUT":
                    st["od_file"] = {"id": "od1", "name": remote.rsplit("/", 1)[-1], "size": len(raw_in), "data": raw_in, "remote": remote}
                    return self._out({"id": "od1", "name": st["od_file"]["name"], "size": len(raw_in)})
                if tail == "content" and m == "GET":
                    return self._out(None, raw=st["od_file"]["data"])
                if tail == "" and m == "GET":
                    return self._out({"id": "od1", "name": st["od_file"]["name"], "size": st["od_file"]["size"]})

        # ---------------- Dropbox ----------------
        if host in ("api.dropboxapi.com", "content.dropboxapi.com"):
            if m == "POST" and path == "/2/users/get_current_account":
                return self._out({"name": {"display_name": "Owner"}, "email": "owner@example.test"})
            if m == "POST" and path == "/2/files/list_folder":
                return self._out({"entries": [{"name": "a.txt", "path_display": "/a.txt", "id": "id:a", ".tag": "file"}], "cursor": "c1", "has_more": False})
            if m == "POST" and path == "/2/files/search_v2":
                return self._out({"matches": [{"metadata": {"metadata": {"id": "id:a", "name": "a.txt", "path_display": "/a.txt"}}}]})
            if m == "POST" and path == "/2/files/get_metadata":
                return self._out({"id": "dbx1", "name": st["dbx_file"]["name"], "size": len(st["dbx_file"]["data"]), "path_display": body["path"]})
            if m == "POST" and path == "/2/files/upload":
                arg = json.loads(headers["Dropbox-API-Arg"])
                st["dbx_file"] = {"name": arg["path"].rsplit("/", 1)[-1], "data": raw_in, "remote": arg["path"], "mode": arg["mode"]}
                return self._out({"id": "dbx1", "name": st["dbx_file"]["name"], "path_display": arg["path"], "size": len(raw_in)})
            if m == "POST" and path == "/2/files/download":
                return self._out(None, raw=st["dbx_file"]["data"])

        # ---------------- Discord ----------------
        if host == "discord.com":
            if m == "GET" and path.endswith("/users/@me"):
                return self._out({"id": "u1", "username": "jarvis"})
            if m == "GET" and path.endswith("/users/@me/guilds"):
                return self._out([{"id": "g1", "name": "Home"}])
            if m == "GET" and path.endswith("/guilds/g1/channels"):
                return self._out([{"id": "c1", "name": "general", "type": 0}])
            if m == "POST" and path.endswith("/channels/c1/messages"):
                st["discord"] = {"id": "dm1", "channel_id": "c1", "content": body["content"]}
                return self._out(st["discord"])
            if m == "GET" and path.endswith("/channels/c1/messages/dm1"):
                return self._out(st["discord"])

        # ---------------- YouTube ----------------
        if host == "www.googleapis.com" and path.startswith("/youtube/v3"):
            if m == "GET" and path.endswith("/channels"):
                return self._out({"items": [{"id": "UC1", "snippet": {"title": "My Channel"}, "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})
            if m == "GET" and path.endswith("/search"):
                return self._out({"items": [{"id": {"videoId": "vid1"}, "snippet": {"title": "Demo video", "channelTitle": "My Channel", "publishedAt": "2026-01-01T00:00:00Z"}}]})
            if m == "GET" and path.endswith("/videos"):
                return self._out({"items": [{"id": "vid1", "snippet": {"title": "Demo video", "channelTitle": "My Channel"}, "statistics": {"viewCount": "12", "likeCount": "3"}}]})
            if m == "GET" and path.endswith("/playlistItems"):
                return self._out({"items": [{"contentDetails": {"videoId": "vid1"}, "snippet": {"title": "Demo video", "position": 0}}]})

        # ---------------- Facebook Pages + WhatsApp Business (same Graph host) ----------------
        if host == "graph.facebook.com":
            if m == "GET" and path == "/v21.0/me":
                return self._out({"id": "page1", "name": "My Page"})
            if m == "POST" and path == "/v21.0/page1/feed":
                st["fb_post"] = {"id": "page1_post1", "message": body["message"]}
                return self._out({"id": "page1_post1"})
            if m == "GET" and path == "/v21.0/page1_post1":
                return self._out(st["fb_post"])
            if m == "GET" and path == "/v21.0/page1/posts":
                return self._out({"data": [st.get("fb_post", {"id": "page1_post1", "message": "Hi"})]})
            if path.startswith("/v21.0/1234567890"):
                if m == "GET" and path == "/v21.0/1234567890":
                    return self._out({"verified_name": "Shop", "display_phone_number": "+15550001111", "quality_rating": "GREEN"})
                if m == "POST" and path == "/v21.0/1234567890/messages":
                    st["wa"] = body
                    return self._out({"messaging_product": "whatsapp", "messages": [{"id": "wamid.1"}]})

        # ---------------- X ----------------
        if host == "api.x.com":
            if m == "GET" and path.endswith("/users/me"):
                return self._out({"data": {"id": "x1", "username": "jarvis", "name": "Jarvis"}})
            if m == "POST" and path.endswith("/tweets"):
                st["tweet"] = {"id": "tw1", "text": body["text"], "author_id": "x1", "created_at": "2026-12-28T10:00:00Z"}
                return self._out({"data": st["tweet"]}, status=201)
            if m == "GET" and path.endswith("/tweets/search/recent"):
                return self._out({"data": [{"id": "tw0", "text": "hello world", "author_id": "x1"}]})
            if m == "GET" and path.endswith("/tweets/tw1"):
                return self._out({"data": st.get("tweet", {"id": "tw1", "text": "hello world", "author_id": "x1"})})

        # ---------------- LinkedIn ----------------
        if host == "api.linkedin.com" and m == "GET" and path == "/v2/userinfo":
            return self._out({"sub": "abc123", "name": "Owner", "email": "owner@example.test"})
        if host == "api.linkedin.com" and m == "POST" and path == "/v2/ugcPosts":
            st["li_post"] = {"id": "urn:li:share:1", "author": body["author"], "text": body["specificContent"]["com.linkedin.ugc.ShareContent"]["shareCommentary"]["text"]}
            return self._out({}, status=201, headers={"x-restli-id": "urn:li:share:1"})
        if host == "api.linkedin.com" and m == "GET" and path == "/rest/posts/urn:li:share:1":
            return self._out({"id": "urn:li:share:1", "specificContent": {"com.linkedin.ugc.ShareContent": {"shareCommentary": {"text": st["li_post"]["text"]}}}})

        # ---------------- Shopify ----------------
        if host.endswith(".myshopify.com"):
            if m == "GET" and path.endswith("/shop.json"):
                return self._out({"shop": {"name": "Demo Store", "myshopify_domain": host}})
            if m == "GET" and path.endswith("/products.json"):
                return self._out({"products": [{"id": 100, "title": "Mug", "status": "active", "variants": [{"price": "9.00"}]}]})
            if m == "POST" and path.endswith("/products.json"):
                p = body["product"]
                st["shopify"] = {"id": 101, "title": p["title"], "status": "active", "variants": [{"price": "10.00"}]}
                return self._out({"product": st["shopify"]}, status=201)
            if m == "GET" and path.endswith("/products/101.json"):
                return self._out({"product": st["shopify"]})
            if m == "GET" and path.endswith("/orders.json"):
                return self._out({"orders": [{"id": 500, "name": "#1001", "total_price": "19.00", "financial_status": "paid", "created_at": "2026-12-01T00:00:00Z"}]})

        # ---------------- WooCommerce ----------------
        if host == "shop.example.test":
            if m == "GET" and path.endswith("/products"):
                return self._out([{"id": 200, "name": "Shirt", "price": "20.00", "stock_status": "instock"}])
            if m == "POST" and path.endswith("/products"):
                st["woo"] = {"id": 201, "name": body["name"], "status": "publish", "regular_price": body.get("regular_price")}
                return self._out(st["woo"], status=201)
            if m == "GET" and path.endswith("/products/201"):
                return self._out(st["woo"])
            if m == "GET" and path.endswith("/orders"):
                return self._out([{"id": 300, "number": "300", "status": "processing", "total": "20.00", "currency": "USD"}])

        # ---------------- Stripe ----------------
        if host == "api.stripe.com":
            if m == "GET" and path.endswith("/v1/account"):
                return self._out({"id": "acct_1", "settings": {"dashboard": {"display_name": "My Shop"}}, "email": "owner@example.test"})
            if m == "POST" and path.endswith("/v1/customers"):
                st["stripe_customer"] = {"id": "cus_1", "email": body["email"], "name": body.get("name", "")}
                return self._out(st["stripe_customer"])
            if m == "GET" and path.endswith("/v1/customers/cus_1"):
                return self._out(st["stripe_customer"])
            if m == "POST" and path.endswith("/v1/payment_links"):
                st["stripe_link"] = {"id": "plink_1", "url": "https://buy.stripe.com/test_1", "active": True}
                return self._out(st["stripe_link"])
            if m == "GET" and path.endswith("/v1/payment_links/plink_1"):
                return self._out(st["stripe_link"])
            if m == "GET" and path.endswith("/v1/customers"):
                return self._out({"data": [st.get("stripe_customer", {"id": "cus_0", "email": "a@example.test", "name": "A"})]})

        # ---------------- PayPal ----------------
        if host in ("api-m.paypal.com", "api-m.sandbox.paypal.com"):
            if m == "POST" and path == "/v1/oauth2/token":
                if not headers.get("Authorization", "").startswith("Basic "):
                    return self._out({"error": "invalid_client"}, status=401)
                return self._out({"access_token": "PAYPAL-ACCESS-TOKEN-1", "expires_in": 3600})
            if m == "GET" and path == "/v1/identity/oauth2/userinfo":
                return self._out({"user_id": "pp1", "name": "Owner", "emails": [{"value": "owner@example.test"}]})
            if m == "POST" and path == "/v2/checkout/orders":
                st["pp_order"] = {"id": "ord1", "status": "CREATED", "amount": body["purchase_units"][0]["amount"]["value"], "links": [{"rel": "approve", "href": "https://www.paypal.com/checkoutnow?token=ord1"}]}
                return self._out({"id": "ord1", "status": "CREATED", "links": st["pp_order"]["links"]}, status=201)
            if m == "GET" and path == "/v2/checkout/orders/ord1":
                return self._out({"id": "ord1", "status": "CREATED", "purchase_units": [{"amount": {"value": st["pp_order"]["amount"]}}]})

        # ---------------- QuickBooks ----------------
        if host in ("quickbooks.api.intuit.com", "sandbox-quickbooks.api.intuit.com"):
            if m == "GET" and path.endswith("/companyinfo/realm1"):
                return self._out({"CompanyInfo": {"CompanyName": "Acme Ltd", "Id": "realm1"}})
            if m == "POST" and path.endswith("/invoice"):
                total = sum(float(x["Amount"]) for x in body["Line"])
                st["qb"] = {"Id": "inv1", "DocNumber": "1001", "TotalAmt": total}
                return self._out({"Invoice": st["qb"]})
            if m == "GET" and path.endswith("/invoice/inv1"):
                return self._out({"Invoice": st["qb"]})
            if m == "GET" and path.endswith("/query"):
                return self._out({"QueryResponse": {"Customer": [{"Id": "c1", "DisplayName": "Pat", "PrimaryEmailAddr": {"Address": "pat@example.test"}}]}})

        # ---------------- HubSpot ----------------
        if host == "api.hubapi.com":
            if m == "GET" and path == "/crm/v3/objects/contacts":
                return self._out({"total": 2, "results": [{"id": "hc0", "properties": {"email": "a@example.test"}}]})
            if m == "POST" and path == "/crm/v3/objects/contacts":
                st["hubspot"] = {"id": "hc1", "properties": {"email": body["properties"]["email"]}}
                return self._out(st["hubspot"], status=201)
            if m == "GET" and path == "/crm/v3/objects/contacts/hc1":
                return self._out({"id": "hc1", "properties": {"email": st["hubspot"]["properties"]["email"]}})
            if m == "POST" and path == "/crm/v3/objects/contacts/search":
                return self._out({"results": [{"id": "hc0", "properties": {"email": "a@example.test"}}]})

        # ---------------- Zoho CRM ----------------
        if host in ("www.zohoapis.com", "www.zohoapis.eu"):
            if m == "GET" and path.endswith("/users"):
                return self._out({"users": [{"full_name": "Owner", "email": "owner@example.test"}]})
            if m == "POST" and path.endswith("/Leads"):
                d = body["data"][0]
                st["zoho"] = {"id": "z1", "Last_Name": d.get("Last_Name"), "Company": d.get("Company")}
                return self._out({"data": [{"code": "SUCCESS", "status": "success", "details": {"id": "z1"}}]}, status=201)
            if m == "GET" and path.endswith("/Leads/z1"):
                return self._out({"data": [st["zoho"]]})
            if m == "GET" and path.endswith("/Leads"):
                return self._out({"data": [{"id": "z0", "Last_Name": "Old", "Company": "Acme", "Email": "old@example.test"}]})
            if m == "GET" and path.endswith("/Contacts"):
                return self._out({"data": [{"id": "zc0", "Last_Name": "Old", "Email": "old@example.test"}]})

        # ---------------- Salesforce ----------------
        if host == "acme.my.salesforce.com":
            if m == "GET" and path.endswith("/limits"):
                return self._out({"DailyApiRequests": {"Max": 15000}})
            if m == "POST" and path.endswith("/sobjects/Lead"):
                st["sf"] = {"Id": "00Q1", "LastName": body.get("LastName"), "Company": body.get("Company")}
                return self._out({"id": "00Q1", "success": True}, status=201)
            if m == "GET" and path.endswith("/sobjects/Lead/00Q1"):
                return self._out(st["sf"])
            if m == "GET" and path.endswith("/query"):
                return self._out({"records": [st.get("sf", {"Id": "00Q0"})], "totalSize": 1})

        # ---------------- Asana ----------------
        if host == "app.asana.com":
            if m == "GET" and path.endswith("/users/me"):
                return self._out({"data": {"gid": "a1", "name": "Owner", "email": "owner@example.test"}})
            if m == "GET" and path.endswith("/workspaces"):
                return self._out({"data": [{"gid": "w1", "name": "Work"}]})
            if m == "GET" and path.endswith("/projects"):
                return self._out({"data": [{"gid": "p1", "name": "Roadmap"}]})
            if m == "GET" and path.endswith("/tasks"):
                return self._out({"data": [{"gid": "t0", "name": "Old", "completed": False}]})
            if m == "POST" and path.endswith("/tasks"):
                st["asana"] = {"gid": "t1", "name": body["data"]["name"]}
                return self._out({"data": st["asana"]}, status=201)
            if m == "GET" and path.endswith("/tasks/t1"):
                return self._out({"data": st["asana"]})

        # ---------------- Jira ----------------
        if host == "acme.atlassian.net":
            if m == "GET" and path.endswith("/rest/api/3/myself"):
                return self._out({"displayName": "Owner", "emailAddress": "owner@example.test"})
            if m == "GET" and path.endswith("/rest/api/3/search"):
                return self._out({"issues": [{"key": "ENG-0", "fields": {"summary": "Old", "status": {"name": "Done"}, "assignee": {"displayName": "Pat"}}}]})
            if m == "POST" and path.endswith("/issue"):
                st["jira"] = {"key": "ENG-1", "id": "10001", "summary": body["fields"]["summary"], "project": body["fields"]["project"]["key"], "adhoc": "description" in body["fields"]}
                return self._out({"key": "ENG-1", "id": "10001", "self": "https://acme.atlassian.net/rest/api/3/issue/10001"}, status=201)
            if m == "GET" and path.endswith("/issue/ENG-1"):
                return self._out({"key": "ENG-1", "fields": {"summary": st["jira"]["summary"], "status": {"name": "To Do"}}})

        # ---------------- GitHub ----------------
        if host == "api.github.com":
            if m == "GET" and path == "/user":
                return self._out({"login": "octo", "name": "Octo"})
            if m == "GET" and path == "/user/repos":
                return self._out([{"full_name": "octo/demo", "private": False, "html_url": "https://github.com/octo/demo"}])
            if m == "GET" and path.endswith("/issues"):
                return self._out([{"number": 1, "title": "Old issue", "state": "open", "html_url": "https://github.com/octo/demo/issues/1"}])
            if m == "POST" and path.endswith("/issues"):
                st["gh"] = {"number": 7, "title": body["title"], "state": "open", "body": body.get("body") or "", "html_url": "https://github.com/octo/demo/issues/7"}
                return self._out(st["gh"], status=201)
            if m == "GET" and path.endswith("/issues/7"):
                title = "Tampered" if tamper else st["gh"]["title"]
                return self._out({"number": 7, "title": title, "state": "open", "body": st["gh"]["body"]})
        return None


CREDS = {
    "gmail": {"token": "ya29.gmail-secret"}, "drive": {"token": "ya29.drive-secret"}, "calendar": {"token": "ya29.cal-secret"},
    "gdocs": {"token": "ya29.docs-secret"}, "gsheets": {"token": "ya29.sheets-secret"},
    "outlook": {"token": "graph-outlook-secret"}, "onedrive": {"token": "graph-onedrive-secret"}, "dropbox": {"token": "sl.dropbox-secret"},
    "discord": {"token": "discord-bot-secret"}, "teams": {"token": "graph-teams-secret"}, "youtube": {"token": "ya29.youtube-secret"},
    "facebook": {"token": "EAAG-facebook-secret"}, "x": {"token": "x-oauth-secret"}, "linkedin": {"token": "li-oauth-secret"},
    "shopify": {"shop": "Demo.myshopify.com", "token": "shpat_shopify-secret"},
    "woocommerce": {"store_url": "https://shop.example.test/", "consumer_key": "ck_woo", "consumer_secret": "cs_woo-secret"},
    "stripe": {"token": "sk_test_stripe-secret"}, "paypal": {"client_id": "paypal-client", "client_secret": "paypal-secret-value"},
    "quickbooks": {"token": "qb-access-secret", "realm_id": "realm1"}, "hubspot": {"token": "pat-hubspot-secret"},
    "zoho": {"token": "zoho-oauth-secret"}, "salesforce": {"token": "sf-access-secret", "instance_url": "https://acme.my.salesforce.com"},
    "asana": {"token": "asana-pat-secret"}, "jira": {"base_url": "https://acme.atlassian.net", "email": "owner@example.test", "token": "jira-api-secret"},
    "github": {"token": "ghp_github-secret-value"}, "whatsapp_business": {"token": "EAAG-wa-secret", "phone_number_id": "1234567890"},
}


class GBuiltConnectorTests(unittest.TestCase):
    def setUp(self):
        self.fake = CloudFake()
        self.conns = build_services(transport=self.fake)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def connect(self, cid, **extra):
        conn = self.conns[cid]
        st = conn.connect({**CREDS[cid], **extra})
        self.assertEqual(st.state, "ready", f"{cid}: {st.detail}")
        return conn

    def test_every_service_spec_is_complete(self):
        ids = [s.id for s in SERVICES]
        self.assertEqual(len(ids), 26)
        self.assertEqual(len(set(ids)), 26)
        for spec in SERVICES:
            self.assertIn(spec.feature, ("G1", "G2", "G3", "G4"))
            self.assertTrue(spec.creds, spec.id)
            self.assertTrue(spec.auth_help, spec.id)
            self.assertTrue(spec.identity is not None or spec.actions or spec.custom, spec.id)
        for cid in G_NEW:
            conn = self.conns[cid]
            self.assertEqual(conn.build_level, "built")
            self.assertEqual(conn.transport, "api")
            self.assertTrue(conn.actions, cid)

    def test_connect_reports_real_account_and_required_fields(self):
        expectations = {
            "gmail": "owner@example.test", "drive": "owner@example.test", "calendar": "Owner calendar", "outlook": "owner@example.test",
            "onedrive": "Owner", "dropbox": "owner@example.test", "discord": "jarvis#u1", "teams": "owner@example.test", "youtube": "My Channel",
            "facebook": "My Page", "x": "jarvis", "linkedin": "Owner", "shopify": "demo.myshopify.com", "stripe": "My Shop",
            "paypal": "owner@example.test", "quickbooks": "Acme Ltd", "zoho": "owner@example.test", "asana": "owner@example.test", "github": "octo",
            "whatsapp_business": "+15550001111",
        }
        for cid, account in expectations.items():
            with self.subTest(cid=cid):
                conn = self.connect(cid)
                self.assertEqual(conn.status().account, account)
                self.assertEqual(conn.status().extra["feature"], next(s.feature for s in SERVICES if s.id == cid))
        # Credential normalisation: Shopify shop handle, trailing slash and scheme.
        self.connect("woocommerce")
        self.assertEqual(self.conns["shopify"]._creds["shop"], "demo")
        self.assertEqual(self.conns["woocommerce"]._creds["store_url"], "https://shop.example.test")
        self.assertEqual(self.conns["zoho"]._creds["api_domain"], "https://www.zohoapis.com")
        # Docs and Sheets have no identity endpoint, so connect does not pretend to check the token.
        docs = self.conns["gdocs"].connect({"token": "ya29.docs-secret"})
        self.assertEqual(docs.state, "ready")
        self.assertIn("no identity endpoint", docs.detail)
        self.assertIn("checked on the first action", docs.detail)
        self.assertEqual(self.conns["gdocs"].observe()["ok"], True)

    def test_missing_or_bad_credentials_are_refused(self):
        with self.assertRaises(ConnectorError) as ctx:
            self.conns["github"].connect({})
        self.assertEqual(ctx.exception.code, "needs_auth")
        self.assertIn("token", ctx.exception.message)
        with self.assertRaises(ConnectorError) as ctx:
            self.conns["shopify"].connect({"shop": "bad handle!", "token": "x"})
        self.assertEqual(ctx.exception.code, "bad_request")
        with self.assertRaises(ConnectorError) as ctx:
            self.conns["salesforce"].connect({"token": "x", "instance_url": "ftp://nope"})
        self.assertEqual(ctx.exception.code, "bad_request")

    def test_paypal_oauth_uses_the_right_host(self):
        conn = self.connect("paypal", sandbox="1")
        token_calls = [c for c in self.fake.calls if c["url"].endswith("/v1/oauth2/token")]
        self.assertEqual(token_calls[0]["url"], "https://api-m.sandbox.paypal.com/v1/oauth2/token")
        self.assertTrue(token_calls[0]["headers"]["Authorization"].startswith("Basic "))
        self.assertEqual(conn._creds["access_token"], "PAYPAL-ACCESS-TOKEN-1")
        self.connect("paypal")
        token_calls = [c for c in self.fake.calls if c["url"].endswith("/v1/oauth2/token")]
        self.assertEqual(token_calls[-1]["url"], "https://api-m.paypal.com/v1/oauth2/token")
        # A rejected client gives needs_auth and never leaks the secret.
        class Reject(CloudFake):
            def _route(self, m, host, path, query, body, raw_in, headers):
                if path == "/v1/oauth2/token":
                    return self._out({"error": "invalid_client", "error_description": "bad secret " + headers.get("Authorization", "")}, status=401)
                return super()._route(m, host, path, query, body, raw_in, headers)
        c = build_services(Reject())["paypal"]
        with self.assertRaises(ConnectorError) as ctx:
            c.connect({"client_id": "id", "client_secret": "super-secret-paypal"})
        self.assertEqual(ctx.exception.code, "needs_auth")
        self.assertNotIn("super-secret-paypal", ctx.exception.message)
        self.assertNotIn("c3VwZXItc2VjcmV0LXBheXBhbA", ctx.exception.message)  # base64 of the secret

    def test_writes_are_verified_by_read_back_on_every_service(self):
        sample = self._upload_file("report.txt", b"quarterly numbers\n")
        cases = [
            ("gmail", "send_message", {"to": "pat@example.test", "subject": "Report", "body": "See attached"}),
            ("drive", "create_folder", {"name": "Reports"}),
            ("drive", "upload_file", {"local_path": sample}),
            ("calendar", "create_event", {"summary": "Standup", "start": "2026-12-29T09:00:00Z", "end": "2026-12-29T09:15:00Z", "attendees": "pat@example.test"}),
            ("gdocs", "create_document", {"title": "Plan"}),
            ("gdocs", "append_text", {"document_id": "doc1", "text": "First line"}),
            ("gsheets", "create_spreadsheet", {"title": "Budget"}),
            ("gsheets", "write_range", {"spreadsheet_id": "ss1", "range": "Sheet1!A1:B2", "values": [["Item", "Cost"], ["Mug", "9"]]}),
            ("gsheets", "append_row", {"spreadsheet_id": "ss1", "range": "Sheet1!A1:B2", "values": ["Cup", "4"]}),
            ("outlook", "send_message", {"to": "pat@example.test", "subject": "Report", "body": "See attached"}),
            ("outlook", "create_event", {"subject": "Review", "start": "2026-12-29T10:00:00Z", "end": "2026-12-29T10:30:00Z"}),
            ("onedrive", "upload_file", {"local_path": sample, "path": "Documents/report.txt"}),
            ("dropbox", "upload_file", {"local_path": sample, "path": "/notes/report.txt"}),
            ("discord", "send_message", {"channel_id": "c1", "text": "Deploy is done"}),
            ("teams", "send_message", {"team_id": "team1", "channel_id": "ch1", "text": "Deploy is done"}),
            ("facebook", "create_post", {"page_id": "page1", "message": "New arrivals"}),
            ("x", "post_tweet", {"text": "New arrivals today"}),
            ("linkedin", "create_post", {"text": "We are hiring"}),
            ("shopify", "create_product", {"title": "Mug", "vendor": "Demo"}),
            ("woocommerce", "create_product", {"name": "Shirt", "regular_price": "20.00"}),
            ("stripe", "create_customer", {"email": "pat@example.test", "name": "Pat"}),
            ("stripe", "create_payment_link", {"price_id": "price_123", "quantity": 2}),
            ("paypal", "create_order", {"amount": "12.50", "currency": "usd", "description": "Mug"}),
            ("quickbooks", "create_invoice", {"customer_id": "c1", "lines": [{"amount": 100, "description": "Design"}, {"amount": 50, "description": "Build"}]}),
            ("hubspot", "create_contact", {"email": "pat@example.test", "firstname": "Pat"}),
            ("zoho", "create_lead", {"last_name": "Patel", "company": "Acme", "email": "pat@example.test"}),
            ("salesforce", "create_lead", {"last_name": "Patel", "company": "Acme", "email": "pat@example.test"}),
            ("asana", "create_task", {"project": "p1", "name": "Ship it", "due_on": "2026-12-31"}),
            ("jira", "create_issue", {"project_key": "ENG", "summary": "Fix login", "description": "Users cannot log in"}),
            ("github", "create_issue", {"repo": "octo/demo", "title": "Fix login", "body": "Steps"}),
        ]
        for cid, action, args in cases:
            with self.subTest(connector=cid, action=action):
                conn = self.conns[cid]
                if conn.status().state != "ready":
                    self.connect(cid)
                result = conn.act(action, dict(args))
                self.assertTrue(result["ok"])
                verdict = conn.verify(action, dict(args), result)
                self.assertTrue(verdict.get("verified"), f"{cid}.{action}: {verdict}")
                self.assertFalse(verdict.get("unverifiable", False))
        # What was really sent, not just a canned reply.
        outgoing = next(c for c in self.fake.calls if c["url"].endswith("/rest/api/3/issue"))
        self.assertEqual(outgoing["body"]["fields"]["project"]["key"], "ENG")
        self.assertEqual(outgoing["body"]["fields"]["description"]["type"], "doc")  # Jira Cloud needs ADF
        gh = next(c for c in self.fake.calls if c["method"] == "POST" and c["url"] == "https://api.github.com/repos/octo/demo/issues")
        self.assertEqual(gh["headers"]["Authorization"], "Bearer ghp_github-secret-value")
        self.assertEqual(gh["headers"]["X-GitHub-Api-Version"], "2022-11-28")
        shop = next(c for c in self.fake.calls if c["method"] == "POST" and c["url"].endswith("/products.json"))
        self.assertEqual(shop["url"], "https://demo.myshopify.com/admin/api/2024-10/products.json")
        self.assertEqual(shop["headers"]["X-Shopify-Access-Token"], "shpat_shopify-secret")
        jira = next(c for c in self.fake.calls if c["url"].endswith("/rest/api/3/issue"))
        self.assertTrue(jira["headers"]["Authorization"].startswith("Basic "))
        teams = next(c for c in self.fake.calls if c["method"] == "POST" and "/channels/ch1/messages" in c["url"])
        self.assertEqual(teams["body"], {"body": {"content": "Deploy is done"}})
        upload = next(c for c in self.fake.calls if c["url"].startswith("https://www.googleapis.com/upload/drive/v3/files"))
        self.assertIn("multipart/related; boundary=jarvis", upload["headers"]["Content-Type"])
        self.assertIn(b'"name": "report.txt"', upload["body"].data)
        self.assertIn(b"quarterly numbers", upload["body"].data)
        # The uploaded file now reads after the Sheets rows were written into separate stores.
        sheet_writes = [c for c in self.fake.calls if "/values/" in c["url"] and c["method"] in ("PUT", "POST")]
        self.assertEqual(sheet_writes[0]["body"], {"values": [["Item", "Cost"], ["Mug", "9"]]})
        self.assertNotIn("secret", json.dumps(self.conns["gmail"].status().dict()))

    def test_failed_read_back_is_reported_as_failed(self):
        conn = self.connect("github")
        issue = conn.act("create_issue", {"repo": "octo/demo", "title": "Fix login"})
        self.assertTrue(conn.verify("create_issue", {"repo": "octo/demo", "title": "Fix login"}, issue)["verified"])
        self.fake.tamper = True
        bad = conn.verify("create_issue", {"repo": "octo/demo", "title": "Fix login"}, issue)
        self.assertFalse(bad["verified"])
        self.assertIn("did not match", bad["detail"])
        # A different title must also fail, even without tampering.
        self.fake.tamper = None
        self.assertFalse(conn.verify("create_issue", {"repo": "octo/demo", "title": "Other title"}, issue)["verified"])
        self.fake.tamper = True
        self.fake.calls.clear()
        tampered = self.connect("gmail")
        sent = tampered.act("send_message", {"to": "pat@example.test", "subject": "Report", "body": "Hi"})
        self.assertFalse(tampered.verify("send_message", {"to": "pat@example.test", "subject": "Report", "body": "Hi"}, sent)["verified"])

    def test_downloads_are_saved_and_verified_by_metadata(self):
        data = b"binary-ish content \x00\x01\x02"
        src = self._upload_file("data.bin", data)
        for cid, upload_args, download_args, remote_id in [
            ("drive", {"local_path": src}, {"id": "up1"}, "up1"),
            ("dropbox", {"local_path": src, "path": "/backup/data.bin"}, {"path": "/backup/data.bin"}, None),
            ("onedrive", {"local_path": src, "path": "Documents/data.bin"}, {"path": "Documents/data.bin"}, None),
        ]:
            with self.subTest(connector=cid):
                conn = self.connect(cid)
                up = conn.act("upload_file", dict(upload_args))
                self.assertTrue(conn.verify("upload_file", dict(upload_args), up)["verified"])
                dest = str(self.dir / f"{cid}-out.bin")
                down_args = {**download_args, "local_path": dest}
                saved = conn.act("download_file", dict(down_args))
                self.assertEqual(Path(dest).read_bytes(), data)
                self.assertEqual(saved["bytes"], len(data))
                verdict = conn.verify("download_file", dict(down_args), saved)
                self.assertTrue(verdict.get("verified"), f"{cid}: {verdict}")
        # The saved size must match the service metadata; a changed local file fails verification.
        dest = self.dir / "drive-out.bin"
        dest.write_bytes(b"short")
        self.assertFalse(self.conns["drive"].verify("download_file", {"id": "up1", "local_path": str(dest)}, {})["verified"])

    def test_upload_guards(self):
        conn = self.connect("drive")
        with self.assertRaises(ConnectorError) as ctx:
            conn.act("upload_file", {"local_path": str(self.dir / "missing.txt")})
        self.assertEqual(ctx.exception.code, "not_found")
        with self.assertRaises(ConnectorError) as ctx:
            conn.act("upload_file", {})
        self.assertEqual(ctx.exception.code, "bad_request")
        with self.assertRaises(ConnectorError) as ctx:
            conn.act("download_file", {})
        self.assertEqual(ctx.exception.code, "bad_request")
        big = self.dir / "big.bin"
        with open(big, "wb") as f:
            f.truncate(20_000_001)
        with self.assertRaises(ConnectorError) as ctx:
            conn.act("upload_file", {"local_path": str(big)})
        self.assertEqual(ctx.exception.code, "too_large")
        # OneDrive simple upload stops at 4 MB.
        od = self.connect("onedrive")
        mid = self.dir / "mid.bin"
        with open(mid, "wb") as f:
            f.truncate(4_000_001)
        with self.assertRaises(ConnectorError) as ctx:
            od.act("upload_file", {"local_path": str(mid), "path": "Documents/mid.bin"})
        self.assertEqual(ctx.exception.code, "too_large")

    def test_read_actions_return_real_data_shapes(self):
        checks = [
            ("gmail", "list_messages", {}, lambda r: r["messages"][0]["id"] == "m1"),
            ("gmail", "read_message", {"id": "m1"}, lambda r: "Hello from the inbox" in r["body"] and r["subject"] == "Welcome"),
            ("drive", "list_files", {}, lambda r: r["files"][0]["id"] == "fld1"),
            ("calendar", "list_events", {}, lambda r: r["events"][0]["id"] == "ev1"),
            ("gdocs", "read_document", {"document_id": "doc1"}, lambda r: r["title"] == "Plan"),
            ("gsheets", "read_range", {"spreadsheet_id": "ss1", "range": "Sheet1!A1:B2"}, lambda r: "values" in r),
            ("outlook", "list_messages", {"folder": "inbox"}, lambda r: r["messages"][0]["subject"] == "Invoice"),
            ("outlook", "read_message", {"id": "m1"}, lambda r: "Hello there" in r["body"]),
            ("outlook", "list_events", {}, lambda r: len(r["events"]) >= 1),
            ("onedrive", "list_files", {}, lambda r: r["files"][0]["name"] == "Docs"),
            ("dropbox", "list_folder", {}, lambda r: r["entries"][0]["name"] == "a.txt"),
            ("dropbox", "search", {"query": "a"}, lambda r: r["matches"][0]["name"] == "a.txt"),
            ("discord", "list_guilds", {}, lambda r: r["guilds"][0]["name"] == "Home"),
            ("discord", "list_channels", {"guild_id": "g1"}, lambda r: r["channels"][0]["id"] == "c1"),
            ("teams", "list_teams", {}, lambda r: r["teams"][0]["name"] == "Engineering"),
            ("teams", "list_channels", {"team_id": "team1"}, lambda r: r["channels"][0]["id"] == "ch1"),
            ("youtube", "search", {"query": "demo"}, lambda r: r["results"][0]["video_id"] == "vid1"),
            ("youtube", "video_info", {"video_id": "vid1"}, lambda r: r["video"]["views"] == "12"),
            ("youtube", "list_playlist_items", {"playlist_id": "UU1"}, lambda r: r["items"][0]["position"] == 0),
            ("facebook", "list_posts", {"page_id": "page1"}, lambda r: len(r["posts"]) == 1),
            ("linkedin", "get_profile", {}, lambda r: r["sub"] == "abc123"),
            ("x", "get_tweet", {"id": "tw1"}, lambda r: r["id"] == "tw1"),
            ("x", "search_recent", {"query": "hello"}, lambda r: r["tweets"][0]["id"] == "tw0"),
            ("shopify", "list_products", {}, lambda r: r["products"][0]["title"] == "Mug"),
            ("shopify", "list_orders", {}, lambda r: r["orders"][0]["name"] == "#1001"),
            ("woocommerce", "list_products", {}, lambda r: r["products"][0]["name"] == "Shirt"),
            ("woocommerce", "list_orders", {}, lambda r: r["orders"][0]["number"] == "300"),
            ("stripe", "list_customers", {}, lambda r: len(r["customers"]) == 1),
            ("quickbooks", "list_customers", {}, lambda r: r["customers"][0]["name"] == "Pat"),
            ("quickbooks", "query", {"sql": "select * from Customer"}, lambda r: "Customer" in r["rows"]),
            ("hubspot", "list_contacts", {}, lambda r: r["contacts"][0]["id"] == "hc0"),
            ("hubspot", "search_contacts", {"query": "a"}, lambda r: len(r["contacts"]) == 1),
            ("zoho", "list_leads", {}, lambda r: "leads" in r),
            ("salesforce", "query", {"soql": "select Id from Lead"}, lambda r: r["total"] == 1),
            ("asana", "list_workspaces", {}, lambda r: r["workspaces"][0]["gid"] == "w1"),
            ("asana", "list_projects", {"workspace": "w1"}, lambda r: r["projects"][0]["name"] == "Roadmap"),
            ("asana", "list_tasks", {"project": "p1"}, lambda r: r["tasks"][0]["gid"] == "t0"),
            ("jira", "search", {}, lambda r: r["issues"][0]["key"] == "ENG-0"),
            ("github", "list_repos", {}, lambda r: r["repos"][0]["full_name"] == "octo/demo"),
            ("github", "list_issues", {"repo": "octo/demo"}, lambda r: r["issues"][0]["number"] == 1),
        ]
        for cid, action, args, check in checks:
            with self.subTest(connector=cid, action=action):
                conn = self.conns[cid]
                if conn.status().state != "ready":
                    self.connect(cid)
                result = conn.act(action, dict(args))
                self.assertTrue(check(result), f"{cid}.{action}: {result}")
        # Read actions have no independent read-back: verify says unknown, not verified.
        verdict = self.conns["github"].verify("list_repos", {}, {"ok": True, "repos": []})
        self.assertTrue(verdict.get("unverifiable"))

    def test_query_guards_and_input_validation(self):
        sf = self.connect("salesforce")
        with self.assertRaises(ConnectorError) as ctx:
            sf.act("query", {"soql": "DELETE FROM Lead"})
        self.assertEqual(ctx.exception.code, "bad_request")
        qb = self.connect("quickbooks")
        with self.assertRaises(ConnectorError) as ctx:
            qb.act("query", {"sql": "update Customer set DisplayName='x'"})
        self.assertEqual(ctx.exception.code, "bad_request")
        gh = self.connect("github")
        with self.assertRaises(ConnectorError) as ctx:
            gh.act("create_issue", {"repo": "octo/demo"})
        self.assertEqual(ctx.exception.code, "bad_request")
        with self.assertRaises(ConnectorError) as ctx:
            gh.act("frobnicate", {})
        self.assertEqual(ctx.exception.code, "unsupported")

    def test_error_mapping_and_secret_scrubbing(self):
        conn = self.connect("github")
        self.fake.fail = (401, {"message": "Bad credentials: ghp_github-secret-value"})
        with self.assertRaises(ConnectorError) as ctx:
            conn.act("list_repos", {})
        self.assertEqual(ctx.exception.code, "needs_auth")
        self.assertNotIn("ghp_github-secret-value", ctx.exception.message)
        self.fake.fail = (429, {"message": "API rate limit exceeded"})
        with self.assertRaises(ConnectorError) as ctx:
            conn.act("list_repos", {})
        self.assertEqual(ctx.exception.code, "rate_limited")
        self.fake.fail = (422, {"message": "Validation Failed"})
        with self.assertRaises(ConnectorError) as ctx:
            conn.act("list_repos", {})
        self.assertEqual(ctx.exception.code, "api_error")
        self.assertIn("Validation Failed", ctx.exception.message)

    def test_whatsapp_business_sends_are_honest_about_no_read_back(self):
        conn = self.connect("whatsapp_business")
        sent = conn.act("send_message", {"to": "+1 (555) 000-1111", "text": "Your order is ready"})
        self.assertEqual(sent["message_id"], "wamid.1")
        self.assertEqual(self.fake.store["wa"]["to"], "15550001111")
        self.assertEqual(self.fake.store["wa"]["type"], "text")
        verdict = conn.verify("send_message", {"to": "15550001111", "text": "Your order is ready"}, sent)
        self.assertFalse(verdict["verified"])
        self.assertTrue(verdict["unverifiable"])
        self.assertIn("no independent read-back", verdict["detail"])
        tmpl = conn.act("send_template", {"to": "15550001111", "template_name": "order_ready", "language": "en_US"})
        self.assertEqual(self.fake.store["wa"]["template"]["name"], "order_ready")
        self.assertTrue(conn.verify("send_template", {}, tmpl)["unverifiable"])
        media = conn.act("send_media", {"to": "15550001111", "media_type": "image", "link": "https://example.test/a.png", "caption": "Receipt"})
        self.assertEqual(self.fake.store["wa"]["image"], {"link": "https://example.test/a.png", "caption": "Receipt"})
        self.assertTrue(conn.verify("send_media", {}, media)["unverifiable"])
        with self.assertRaises(ConnectorError) as ctx:
            conn.act("send_message", {"to": "123", "text": "short number"})
        self.assertEqual(ctx.exception.code, "bad_request")

    def _upload_file(self, name, data):
        path = self.dir / name
        path.write_bytes(data)
        return str(path)


class GRegistryTests(unittest.TestCase):
    def setUp(self):
        self.fake = CloudFake()
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

        class Auto:
            def close(self):
                pass

        self.auto = Auto()

    def tearDown(self):
        self.tmp.cleanup()

    def registry(self, features=None):
        return ConnectorRegistry(self.auto, VoiceStub(), self.home, transport=self.fake, features=features)

    def test_catalog_lists_all_connectors_with_honest_levels(self):
        reg = self.registry()
        items = {x["id"]: x for x in reg.list()}
        self.assertEqual([x["id"] for x in reg.list()], CONNECTOR_ORDER)
        self.assertEqual(CONNECTOR_ORDER[:4], ["whatsapp", "telegram", "telegram_personal", "instagram"])
        for cid in G_NEW:
            self.assertIn(cid, items)
            self.assertEqual(items[cid]["build_level"], "built", cid)
            self.assertEqual(items[cid]["transport"], "api", cid)
            self.assertTrue(items[cid]["extra"]["cred_fields"], cid)
            self.assertTrue(items[cid]["extra"]["auth_help"], cid)
        self.assertEqual(items["gmail"]["extra"]["cred_fields"], ["token"])
        self.assertEqual(items["shopify"]["extra"]["cred_fields"], ["shop", "token"])
        self.assertEqual(items["paypal"]["extra"]["cred_fields"], ["client_id", "client_secret", "sandbox"])
        # Gmail/Drive/Calendar/Outlook moved from browser shells to API connectors.
        for cid in ("gmail", "drive", "calendar", "outlook"):
            self.assertEqual(items[cid]["transport"], "api")
        self.assertEqual(items["instagram"]["build_level"], "shell")
        self.assertEqual(items["telegram_personal"]["build_level"], "shell")
        self.assertEqual(items["whatsapp"]["build_level"], "beta")
        self.assertEqual(items["slack"]["build_level"], "built")
        self.assertEqual(set(reg.actions()) >= set(G_NEW), True)
        self.assertIn("send_message", reg.actions()["gmail"])
        self.assertIn("upload_file", reg.actions()["drive"])
        self.assertIn("create_post", reg.actions()["linkedin"])

    def test_registry_connect_act_verify_and_saved_credentials(self):
        reg = self.registry()
        st = reg.connect("gmail", CREDS["gmail"])
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["account"], "owner@example.test")
        sent = reg.act("gmail", "send_message", {"to": "pat@example.test", "subject": "Hi", "body": "Hello"})
        verdict = reg.verify("gmail", "send_message", {"to": "pat@example.test", "subject": "Hi", "body": "Hello"}, sent)
        self.assertEqual(verdict["state"], "verified")
        self.assertTrue(verdict["verified"])
        raw = (self.home / "connector-secrets.json").read_text()
        self.assertNotIn("ya29.gmail-secret", raw)
        self.assertNotIn("ya29.gmail-secret", json.dumps(reg.list()))
        # A fresh registry restores the token from the protected store and re-checks it with /profile.
        self.fake.calls.clear()
        reg2 = self.registry()
        self.assertEqual(reg2.status("gmail")["state"], "ready")
        self.assertEqual(reg2.status("gmail")["account"], "owner@example.test")
        self.assertTrue(any(c["url"].endswith("/profile") for c in self.fake.calls))
        # Extra credential fields (shop, sandbox, instance_url) are saved too, so restore works.
        reg2.connect("shopify", CREDS["shopify"])
        reg2.connect("zoho", {"token": "zoho-oauth-secret"})
        self.fake.calls.clear()
        reg3 = self.registry()
        self.assertEqual(reg3.status("shopify")["state"], "ready")
        self.assertEqual(reg3.status("zoho")["state"], "ready")
        self.assertEqual(reg3.disconnect("shopify")["state"], "disconnected")
        self.assertEqual((self.home / "connector-secrets.json").read_text().count("shpat_"), 0)

    def test_registry_verify_returns_three_states(self):
        reg = self.registry()
        reg.connect("whatsapp_business", CREDS["whatsapp_business"])
        sent = reg.act("whatsapp_business", "send_message", {"to": "15550001111", "text": "Ready"})
        unknown = reg.verify("whatsapp_business", "send_message", {"to": "15550001111", "text": "Ready"}, sent)
        self.assertEqual(unknown["state"], "unknown")
        self.assertFalse(unknown["verified"])
        reg.connect("github", CREDS["github"])
        issue = reg.act("github", "create_issue", {"repo": "octo/demo", "title": "Bug"})
        ok = reg.verify("github", "create_issue", {"repo": "octo/demo", "title": "Bug"}, issue)
        self.assertEqual(ok["state"], "verified")
        failed = reg.verify("github", "create_issue", {"repo": "octo/demo", "title": "Different"}, issue)
        self.assertEqual(failed["state"], "failed")
        read = reg.verify("github", "list_repos", {}, {"ok": True, "repos": []})
        self.assertEqual(read["state"], "unknown")

    def test_feature_switches_disable_their_groups(self):
        off = {"G2", "G4"}
        reg = self.registry(features=lambda fid: fid not in off)
        items = {x["id"]: x for x in reg.list()}
        self.assertEqual(items["discord"]["state"], "disconnected")
        self.assertEqual(items["discord"]["extra"]["feature"], "G2")
        with self.assertRaises(ConnectorError) as ctx:
            reg.connect("discord", CREDS["discord"])
        self.assertEqual(ctx.exception.code, "feature_disabled")
        self.assertIn("G2", ctx.exception.message)
        with self.assertRaises(ConnectorError) as ctx:
            reg.connect("whatsapp_business", CREDS["whatsapp_business"])
        self.assertEqual(ctx.exception.code, "feature_disabled")
        # A saved token for a disabled group stays on disk and is restored once the switch is on again.
        reg2 = self.registry()
        self.assertEqual(reg2.connect("github", CREDS["github"])["state"], "ready")
        reg3 = self.registry(features=lambda fid: fid != "G3")
        self.assertEqual(reg3.status("github")["state"], "disconnected")
        self.assertIsNone(self.fake.fail)
        self.assertTrue(reg3.secrets.get("github"))
        reg4 = self.registry()
        self.assertEqual(reg4.status("github")["state"], "ready")
        # Enabled groups still work while others are off.
        self.assertEqual(reg3.connect("gmail", CREDS["gmail"])["state"], "ready")


if __name__ == "__main__":
    unittest.main()
