"""Designed signatures: made safe, sent as HTML, with images served by link."""

import io
import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from PIL import Image

from audit.actors import Actor
from conftest import make_user
from crm.channels.fake import FakeAdapter
from crm.contacts import services as contacts
from crm.sending import delivery, gateway, registry
from crm.templates import services, signature_html
from crm.templates.models import SignatureImage
from workspaces.models import Role
from workspaces.services import create_workspace

pytestmark = pytest.mark.django_db
SYSTEM = Actor.system("test")
DESIGN = (
    '<table><tr><td style="color: #123456"><b>{{contact.first_name}} team</b><br>'
    '<a href="https://acme.test">Website</a></td></tr></table>'
)


def test_unsafe_markup_never_survives():
    dirty = (
        '<script>alert(1)</script><img src="javascript:alert(1)" onerror="x()" alt="logo">'
        '<a href=" JavaScript:alert(1)" onclick="x()">go</a>'
        '<div style="color: red; background-image: url(https://x.test/a); position: fixed">'
        "<iframe src=//x></iframe><form><input></form>ok &lt;b&gt;</div>"
    )
    markup, text = signature_html.clean(dirty)
    assert markup == ('<img alt="logo"><a>go</a><div style="color: red">ok &lt;b&gt;</div>')
    assert "alert" not in text and "ok <b>" in text


def test_the_plain_text_follows_the_design():
    _, text = signature_html.clean(DESIGN)
    assert text == "{{contact.first_name}} team\nWebsite (https://acme.test)"


def test_a_designed_signature_is_sent_as_html(workspace):
    person = contacts.create_contact(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        data={"first_name": "<Ada>", "email": "ada@example.com"},
    )
    adapter = FakeAdapter("email")
    registry.register("email", lambda: adapter)
    signature = services.save_signature(
        workspace_id=workspace.pk, actor=SYSTEM, name="Design", body="", html=DESIGN
    )
    rendered = services.render_text(
        workspace.pk, person.pk, subject="S", body="Hi <there>", signature_id=signature.pk
    )
    assert rendered.body == "Hi <there>\n\n<Ada> team\nWebsite (https://acme.test)"
    outcome = gateway.send(
        workspace_id=workspace.pk,
        actor=SYSTEM,
        contact_id=person.pk,
        channel="email",
        body=rendered.body,
        options=rendered.options,
    )
    delivery.deliver(workspace_id=workspace.pk, message_id=outcome.message.pk, final_attempt=True)
    sent = adapter.sent[-1]
    assert sent.body == rendered.body
    assert "Hi &lt;there&gt;" in sent.html and "&lt;Ada&gt; team</b>" in sent.html
    assert sent.html.count("Website") == 1  # the design replaces the text signature


def png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (1200, 300), "red").save(out, "PNG")
    return out.getvalue()


def upload(client, ws, data, name="logo.png"):
    return client.post(
        "/api/v1/crm/email/signature-images",
        data={"file": SimpleUploadedFile(name, data)},
        headers={"X-Workspace-ID": str(ws.pk)},
    )


def test_images_are_checked_shrunk_and_served(workspace, owner, settings):
    settings.PUBLIC_BASE_URL = "https://app.test"
    admin = Client()
    admin.force_login(owner)
    made = upload(admin, workspace, png())
    assert made.status_code == 201, made.content
    assert (made.json()["width"], made.json()["height"]) == (600, 150)
    path = made.json()["url"].removeprefix("https://app.test")
    served = Client().get(path)  # a mail program has no session
    assert served.status_code == 200 and served["Content-Type"] == "image/png"
    assert Client().get(path + "x").status_code == 404
    assert upload(admin, workspace, b"<svg onload=x>", "a.svg").status_code == 422
    settings.CRM_SIGNATURE_IMAGE_MAX_BYTES = 10
    assert upload(admin, workspace, png()).status_code == 422


def test_image_upload_needs_membership_and_permission(workspace, owner):
    viewer = Client()
    viewer.force_login(make_user("v@example.com", workspace, Role.VIEWER))
    assert upload(viewer, workspace, png()).status_code == 403
    other = create_workspace(name="Other Co", owner=owner)
    # A workspace the caller does not belong to is answered as if none had been named.
    refused = upload(viewer, other, png())
    assert refused.status_code == 422 and refused.json()["code"] == "workspace_required"
    assert not SignatureImage.objects.for_workspace(other.pk).exists()


def test_the_api_stores_the_design(workspace, owner):
    admin = Client()
    admin.force_login(owner)
    made = admin.post(
        "/api/v1/crm/email/signatures",
        data=json.dumps({"name": "D", "html": '<p onclick="x()">Hello</p>'}),
        content_type="application/json",
        headers={"X-Workspace-ID": str(workspace.pk)},
    )
    assert made.status_code == 201, made.content
    assert (made.json()["html"], made.json()["body"]) == ("<p>Hello</p>", "Hello")
