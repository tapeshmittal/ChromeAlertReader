"""
Local configuration for ChromeAlertReader.

Copy this file to config_local.py and fill in your own Warrior Trading
session values. config_local.py is gitignored so your credentials never
get committed.

To find your values:
  1. Log in to Warrior Trading in your normal Chrome browser
  2. Open the chatroom (chatroom.warriortrading.com/dashboard?...)
  3. Copy the `hash` and `userId` query parameters from the URL
  4. Paste them below
"""

# The session hash from your chatroom URL's `hash=` query parameter.
# Example: "734abdb4d"
WARRIOR_HASH = "REPLACE_ME_WITH_YOUR_HASH"

# Your Warrior Trading user ID from the `userId=` query parameter.
# Example: "217130"
WARRIOR_USER_ID = "REPLACE_ME_WITH_YOUR_USER_ID"

# Source code identifier - usually "WT". Leave as-is unless you know better.
WARRIOR_SOURCE_CODE = "WT"
