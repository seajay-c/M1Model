#!/usr/bin/env bash
# Phase 1: turn the MacBook into a dedicated, always-on server (plan.md Phase 1).
# Run on the Mac as m1max:  bash scripts/phase1-harden.sh
# Asks for your password once. Safe to re-run.
set -uo pipefail

log()  { printf '\n==> %s\n' "$*"; }
warn() { printf '    !! %s\n' "$*"; }

[[ "$(uname -s)" == "Darwin" ]] || { echo "macOS only"; exit 1; }
eval "$(/opt/homebrew/bin/brew shellenv)"

sudo -v
while true; do sudo -n true; sleep 50; kill -0 "$$" 2>/dev/null || exit; done 2>/dev/null &

# 1. Power: never sleep, wake on LAN, restart after power loss
log "Power settings"
sudo pmset -a sleep 0 disksleep 0 powernap 0 womp 1 autorestart 1 standby 0 autopoweroff 0
sudo pmset -a disablesleep 1          # lid can be closed without sleeping
sudo pmset -a powermode 2 2>/dev/null || warn "High Power Mode not supported here"
# Screen off after 1 min saves heat; the machine itself stays awake.
sudo pmset -a displaysleep 1

# 2. Background services that eat RAM/CPU
log "Spotlight off"
sudo mdutil -a -i off >/dev/null || warn "mdutil failed"

log "Time Machine off"
sudo tmutil disable 2>/dev/null || true

log "Siri off"
defaults write com.apple.assistant.support "Assistant Enabled" -bool false
defaults write com.apple.Siri StatusMenuVisible -bool false

log "Reduce transparency + motion"
defaults write com.apple.universalaccess reduceTransparency -bool true 2>/dev/null || warn "set manually: Accessibility > Display"
defaults write com.apple.universalaccess reduceMotion -bool true 2>/dev/null || true

# 3. No surprise reboots from updates
log "Automatic macOS updates off"
sudo softwareupdate --schedule off >/dev/null 2>&1 || true
P=/Library/Preferences/com.apple.SoftwareUpdate
sudo defaults write $P AutomaticCheckEnabled -bool false
sudo defaults write $P AutomaticDownload -bool false
sudo defaults write $P AutomaticallyInstallMacOSUpdates -bool false
sudo defaults write $P ConfigDataInstall -bool true      # keep security data files
sudo defaults write $P CriticalUpdateInstall -bool true
sudo defaults write /Library/Preferences/com.apple.commerce AutoUpdate -bool false

# 4. Auto-login after reboot (FileVault is off, which this requires)
log "Auto-login for $USER"
if [[ "$(sudo defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser 2>/dev/null)" == "$USER" ]]; then
  echo "    already set"
else
  echo "    Enter your Mac login password when asked:"
  sudo sysadminctl -autologin set -userName "$USER" -password - || warn "auto-login failed; set in System Settings > Users & Groups"
fi

# 5. Firewall: on, stealth, signed Apple services (sshd) allowed
log "Firewall"
FW=/usr/libexec/ApplicationFirewall/socketfilterfw
sudo $FW --setglobalstate on >/dev/null
sudo $FW --setstealthmode on >/dev/null
sudo $FW --setallowsigned on >/dev/null
sudo $FW --setallowsignedapp on >/dev/null
sudo systemsetup -getremotelogin 2>/dev/null | grep -q On || sudo systemsetup -f -setremotelogin on

# 6. Tailscale as a system daemon (runs with nobody logged in)
log "Tailscale"
brew list tailscale >/dev/null 2>&1 || brew install tailscale
sudo brew services start tailscale >/dev/null
sleep 3
sudo $FW --add /opt/homebrew/opt/tailscale/bin/tailscaled >/dev/null 2>&1
sudo $FW --unblockapp /opt/homebrew/opt/tailscale/bin/tailscaled >/dev/null 2>&1
if tailscale status >/dev/null 2>&1; then
  echo "    already logged in: $(tailscale ip -4 2>/dev/null)"
else
  echo "    Open the login link below in a browser to add this Mac to your tailnet:"
  sudo tailscale up --hostname m1max
fi

# 7. Homebrew on PATH for non-interactive SSH (rsync, uv, etc.)
grep -q 'brew shellenv' ~/.zshenv 2>/dev/null || echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zshenv

# Summary
log "Check"
pmset -g | grep -E ' (sleep|disablesleep|autorestart|womp|powermode) '
mdutil -s / 2>/dev/null | tail -1
$FW --getglobalstate
echo "    tailscale: $(tailscale ip -4 2>/dev/null || echo 'not up')"
echo "    autologin: $(sudo defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser 2>/dev/null || echo none)"

cat <<'EOF'

Manual steps (no reliable command for these):
  - System Settings > Apple Intelligence & Siri: turn off
  - System Settings > [your name] > iCloud: turn off sync you don't need
  - System Settings > General > Login Items: remove anything non-essential
  - Battery: keep on AC. Optional charge cap: `brew install batt`

Then reboot:  sudo reboot
After it comes back, tell Claude "rebooted" to check baseline memory.
EOF
