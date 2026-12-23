# M.O.M by Twenty2

Meeting bot for Google Meet: joins the call, transcribes it, writes the minutes and keeps the audio and video.

| Folder | What it is | Language |
|---|---|---|
| `server/` | M.O.M server: API, minutes page, transcription, minutes writer, video | Python 3.12 (FastAPI) |
| `bot/` | The bot that joins the meeting. [Attendee](https://github.com/attendee-labs/attendee) with M.O.M changes, Elastic License 2.0 (`bot/LICENSE`) | Python (Django, Celery) and JavaScript |
| `addon/` | Google Calendar side panel | Google Apps Script (JavaScript) |

Secrets are read from files and environment variables. None are stored in this repository.
