EMS - Event Management System

Technology: HTML, CSS, JavaScript, Python, Flask and SQLite only.

Local URL:
  http://ems.localhost:5000
  or http://127.0.0.1:5000

Local development login accounts are created automatically on first run by app.py.
Production runs do not create demo accounts.

Run:
  1. python -m venv .venv
  2. .venv\Scripts\activate
  3. pip install -r requirements.txt
  4. python app.py

The app runs locally and stores event and account changes in the local SQLite
database (ems.db). It does not redirect to an external hosting site.

Notifications:
  Admins can send in-app announcements to all students, all faculty, or both.
  Notifications appear in the Notifications page, where users can mark them
  as read. Approved students automatically receive an in-app reminder one day
  before an event. The reminder scheduler runs while the EMS app process is
  running; no email or SMTP configuration is required.

Password changes:
  Signed-in users can change their password from Profile after entering their
  current password. If a student or faculty member forgets their password, an
  administrator can set a new one from Students & Faculty > Reset password.
  Passwords are stored as hashes; administrators cannot view existing passwords.
  Share a reset password securely with the user.

Event registration:
  Student registrations close starting one calendar day before the event date.
  The event page and event listings show "Registration Closed", and the server
  rejects new registrations after the closing time.

Faculty coordination:
  Admins assign or change each event's faculty coordinator. Assigned Events and
  Review Registrations are separate faculty pages. Registration history can be
  filtered by event, status, and event date.

Reports and profile:
  Admins can download registration, attendance, and results reports as CSV.
  Signed-in users can open Profile to update their name; students can also
  update their department. Password changes require the current password.
  Students can submit or update feedback for completed events from their
  dashboard or My Registrations page, which shows whether feedback was submitted.

Production deployment:
  Flask debug mode is disabled. Set EMS_ENV=production and provide a stable
  EMS_SECRET_KEY of at least 32 characters. Production startup refuses to
  run if a default demo account is still present in ems.db; remove or replace
  those accounts before deployment, and provision a non-demo administrator
  account. Use HTTPS when hosting publicly.

PythonAnywhere deployment:
  Keep this public GitHub repository limited to source code. The .gitignore
  excludes .env files, SQLite databases, zip archives, and virtual environments.
  In PythonAnywhere, clone the repository into your home directory and install
  requirements.txt in a virtualenv. In the WSGI configuration file, set
  EMS_ENV=production, set EMS_SECRET_KEY to a private random value of at least
  32 characters, and set EMS_DB_PATH to an absolute path outside the cloned
  repository (for example, /home/yourusername/.local/share/ems/ems.db) before
  importing app as the WSGI application. Create that private directory first.

  To keep the current event and registration data, back up ems.db and upload it
  separately through PythonAnywhere's authenticated Files page to that private
  path. Never commit or attach either database to a public GitHub repository.
  Before starting with EMS_ENV=production, replace any default demo accounts
  with real administrator accounts. Keep .env credentials and the WSGI secret
  private. A fresh database can instead be created automatically at EMS_DB_PATH.

The interface uses a Gujarat Vidyapith-inspired institutional palette and a locally bundled emblem-style mark based on the university's public emblem reference.
