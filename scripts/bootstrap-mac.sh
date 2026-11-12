#!/usr/bin/env bash
# Base dependencies for the M1 Max LLM server. Idempotent: safe to re-run.
# Run as the m1max user (not root). Prompts for sudo once for the Homebrew install.
set -euo pipefail

log() { printf '\n==> %s\n' "$*"; }

[[ "$(uname -s)" == "Darwin" ]] || { echo "macOS only"; exit 1; }
[[ "$(uname -m)" == "arm64" ]]  || { echo "expected arm64 (Apple Silicon)"; exit 1; }

# Ask for the password once up front and keep sudo alive until the script exits.
sudo -v
while true; do sudo -n true; sleep 50; kill -0 "$$" 2>/dev/null || exit; done 2>/dev/null &

log "Machine inventory (Phase 0)"
sw_vers
system_profiler SPHardwareDataType | grep -E 'Model Name|Chip|Memory'
df -h /

# 1. Xcode Command Line Tools (compilers, make, system git)
if ! xcode-select -p >/dev/null 2>&1; then
  log "Installing Xcode Command Line Tools"
  # Headless install: trigger the softwareupdate listing, then install it.
  touch /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
  PROD=$(softwareupdate -l 2>/dev/null | grep -E '\*.*Command Line Tools' | tail -1 | sed 's/^.*Label: //; s/^ *\* *//')
  sudo softwareupdate -i "$PROD" --verbose
  rm -f /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
else
  log "Xcode CLT already installed: $(xcode-select -p)"
fi

# 2. Homebrew
if ! command -v brew >/dev/null 2>&1 && [[ ! -x /opt/homebrew/bin/brew ]]; then
  log "Installing Homebrew"
  NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
fi
eval "$(/opt/homebrew/bin/brew shellenv)"
grep -q 'brew shellenv' ~/.zprofile 2>/dev/null || echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zprofile
export HOMEBREW_NO_ANALYTICS=1
brew analytics off

# 3. Core CLI packages
log "Installing brew packages"
brew install \
  git git-lfs gh \
  python@3.12 uv \
  rsync tmux htop btop jq wget curl \
  cmake ninja pkg-config \
  ripgrep fd tree watch
git lfs install

# 4. Python tooling (global CLIs live in uv's tool dir, not system Python)
log "Installing Python CLI tools via uv"
uv tool install --upgrade "huggingface_hub[cli,hf_transfer]"
uv tool update-shell || true

# 5. Directory layout
log "Creating directory layout"
mkdir -p ~/Repos/mine ~/models/hf ~/models/gguf ~/cache ~/logs ~/.config/m1model
chmod 700 ~/.config/m1model

# HF cache on ~/models so weights live in one place
grep -q 'HF_HOME' ~/.zprofile || cat >> ~/.zprofile <<'EOF'
export HF_HOME="$HOME/models/hf"
export HF_HUB_ENABLE_HF_TRANSFER=1
EOF

log "Versions"
git --version
python3.12 --version
uv --version
brew --version | head -1
echo
echo "Done. Open a new shell (or: source ~/.zprofile) to pick up PATH/env changes."
