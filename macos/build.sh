#!/usr/bin/env bash
# Builds build/C-lern.app, the window of the platform, for the checkout this script is in.
#
#   macos/build.sh             build and sign (ad hoc), print the path
#   macos/build.sh --install   also copy it to /Applications (or ~/Applications)
#
# CLERN_APP_INSTALL_DIR replaces /Applications, for trying the installation out.
# Needs Xcode or its command line tools; no Xcode project, no third-party dependencies.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
checkout="$(cd "$here/.." && pwd)"
build="$checkout/build"
work="$build/macos"
app="$build/C-lern.app"

install=false
for argument in "$@"; do
  case "$argument" in
    --install) install=true ;;
    -h | --help)
      sed -n '2,9s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"
      exit 0
      ;;
    *)
      echo "build.sh: unknown option $argument (try --help)" >&2
      exit 2
      ;;
  esac
done

step() { printf '\033[1m==> %s\033[0m\n' "$*"; }
fail() {
  echo "build.sh: $*" >&2
  exit 1
}

# A string as a JSON literal; paths need only backslashes and quotes escaped.
json_string() {
  local text="${1//\\/\\\\}"
  text="${text//\"/\\\"}"
  printf '"%s"' "$text"
}

version="$(awk -F'"' '/^\[/ { project = ($0 == "[project]") }
  project && /^version *=/ { print $2; exit }' "$checkout/pyproject.toml")"
[[ -n "$version" ]] || fail "no version in the [project] table of pyproject.toml"
arch="$(uname -m)"

rm -rf "$work" "$app"
mkdir -p "$work"

step "Compiling C-lern $version for $arch"
xcrun --sdk macosx swiftc -O -swift-version 6 -warnings-as-errors \
  -target "$arch-apple-macos13.0" \
  -o "$work/C-lern" "$here"/Sources/*.swift

step "Drawing the icon"
xcrun --sdk macosx swiftc -O -swift-version 6 -warnings-as-errors \
  -o "$work/make-icon" "$here/icon/make-icon.swift"
"$work/make-icon" "$work/icon-1024.png"
iconset="$work/AppIcon.iconset"
mkdir "$iconset"
for size in 16 32 128 256 512; do
  sips -z "$size" "$size" "$work/icon-1024.png" --out "$iconset/icon_${size}x${size}.png" >/dev/null
  double=$((size * 2))
  sips -z "$double" "$double" "$work/icon-1024.png" \
    --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil --convert icns --output "$work/AppIcon.icns" "$iconset"

step "Assembling $app"
contents="$app/Contents"
mkdir -p "$contents/MacOS" "$contents/Resources/ru.lproj"
cp "$work/C-lern" "$contents/MacOS/C-lern"
cp "$here/Info.plist" "$contents/Info.plist"
plutil -replace CFBundleShortVersionString -string "$version" "$contents/Info.plist"
plutil -replace CFBundleVersion -string "$version" "$contents/Info.plist"
plutil -lint -s "$contents/Info.plist"
cp "$work/AppIcon.icns" "$contents/Resources/AppIcon.icns"
for theme in day dusk; do
  cp "$here/world/$theme.webp" "$contents/Resources/world-$theme.webp"
done
printf 'APPL????' >"$contents/PkgInfo"

python="$checkout/.venv/bin/python"
cat >"$contents/Resources/launch.json" <<EOF
{
  "command": [$(json_string "$python"), "-m", "clern.desktop", "run", "--watch-stdin"],
  "directory": $(json_string "$checkout"),
  "environment": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
}
EOF
plutil -convert xml1 -o /dev/null "$contents/Resources/launch.json" ||
  fail "launch.json is not valid JSON"
[[ -x "$python" ]] || echo "build.sh: warning: $python does not exist yet (run uv sync)" >&2

step "Signing (ad hoc)"
codesign --force --sign - "$app"
codesign --verify --strict "$app"

if $install; then
  destination="${CLERN_APP_INSTALL_DIR:-/Applications}"
  [[ -w "$destination" ]] || destination="$HOME/Applications"
  mkdir -p "$destination"
  target="$destination/C-lern.app"
  if pgrep -f -- "$target/Contents/MacOS/C-lern" >/dev/null; then
    fail "$target is running; quit it and run build.sh --install again"
  fi
  step "Installing $target"
  staging="$destination/.C-lern.app.new"
  rm -rf "$staging"
  ditto "$app" "$staging"
  rm -rf "$target"
  mv "$staging" "$target"
  echo "$target"
else
  echo "$app"
fi
