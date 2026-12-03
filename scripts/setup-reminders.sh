#!/bin/bash
# Turns on the daily reminder emails: creates one random shared secret and stores it in
#   - the App Service setting REMINDER_SECRET (the app checks it), and
#   - the GitHub Actions secret REMINDER_SECRET (the daily workflow sends it).
# The secret is never printed. Rerunning replaces it in both places.
# Usage: ./scripts/setup-reminders.sh [app-name] [github-owner/repo]
set -euo pipefail

RG="cs345-speech-rg"
APP="${1:-cs345-minutes-bot-4f7a}"
REPO="${2:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}"

SECRET="$(openssl rand -hex 32)"
az webapp config appsettings set -g "$RG" -n "$APP" --settings REMINDER_SECRET="$SECRET" --output none
printf '%s' "$SECRET" | gh secret set REMINDER_SECRET --repo "$REPO"
unset SECRET

echo "Reminders are on: the 'Daily task reminders' workflow runs every day at 14:00 UTC."
echo "Test it now (no emails sent): gh workflow run reminders.yml -f dry_run=true"
