"""One-shot Attendee setup inside the Attendee image: migrate the database, then (first run only) create the organization,
project and the API key M.O.M uses, written to /secrets/attendee_api_key (M.O.M's state folder). Never prints the key."""
import os, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "attendee.settings.mom")
django.setup()
from django.core.management import call_command
call_command("migrate", interactive=False, verbosity=0)
from accounts.models import Organization
from bots.models import ApiKey, Project
dst = "/secrets/attendee_api_key"
if os.path.exists(dst) and os.path.getsize(dst) > 0:
    print("attendee-init: database migrated; API key already present")
else:
    org = Organization.objects.filter(name="MOM").first() or Organization.objects.create(name="MOM")
    proj = Project.objects.filter(name="MOM", organization=org).first() or Project.objects.create(name="MOM", organization=org)
    _, key = ApiKey.create(project=proj, name="mom-server")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w") as f: f.write(key)
    os.chmod(dst, 0o640)
    os.chown(dst, int(os.environ.get("MOM_UID", "1001")), int(os.environ.get("MOM_GID", "1001")))
    os.chown(os.path.dirname(dst), int(os.environ.get("MOM_UID", "1001")), int(os.environ.get("MOM_GID", "1001")))
    print("attendee-init: database migrated; organization, project and API key created")
rec = "/recordings"                                             # shared by the bot (uid 1000) and M.O.M (group MOM_GID)
for d in (rec, rec + "/tmp", rec + "/done"):
    os.makedirs(d, exist_ok=True); os.chown(d, 1000, int(os.environ.get("MOM_GID", "1001"))); os.chmod(d, 0o2770)
