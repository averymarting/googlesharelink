#!/usr/bin/env bash
set -Eeuo pipefail

echo "=== Waiting for Android emulator to become available in ADB ==="
DEVICE=""
for attempt in $(seq 1 60); do
  adb start-server >/dev/null 2>&1 || true
  DEVICE="$(adb devices | awk 'NR > 1 && $2 == "device" { print $1; exit }')"
  if [[ -n "$DEVICE" ]]; then
    if adb -s "$DEVICE" get-state >/dev/null 2>&1; then
      break
    fi
    DEVICE=""
  fi
  echo "Waiting for an online ADB device ($attempt/60)..."
  sleep 5
done

if [[ -z "$DEVICE" ]]; then
  echo "::error::Android emulator never became online in ADB."
  adb devices -l || true
  exit 1
fi

export ANDROID_SERIAL="$DEVICE"
echo "Using Android device: $ANDROID_SERIAL"
adb devices -l

echo "=== Waiting for Android system boot ==="
BOOTED=""
for attempt in $(seq 1 90); do
  BOOTED="$(adb -s "$ANDROID_SERIAL" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r' || true)"
  if [[ "$BOOTED" == "1" ]]; then
    break
  fi
  echo "Waiting for Android boot ($attempt/90)..."
  sleep 5
done

if [[ "$BOOTED" != "1" ]]; then
  echo "::error::Android emulator did not finish booting."
  adb devices -l || true
  adb -s "$ANDROID_SERIAL" logcat -d -t 250 || true
  exit 1
fi

echo "Emulator booted."
adb -s "$ANDROID_SERIAL" shell input keyevent 82 || true
adb -s "$ANDROID_SERIAL" shell settings put global window_animation_scale 0
adb -s "$ANDROID_SERIAL" shell settings put global transition_animation_scale 0
adb -s "$ANDROID_SERIAL" shell settings put global animator_duration_scale 0

echo "=== Verify Google app package ==="
GOOGLE_PACKAGE="com.google.android.googlequicksearchbox"
if ! adb -s "$ANDROID_SERIAL" shell pm path "$GOOGLE_PACKAGE" | grep -q '^package:'; then
  echo "::error::Google app package $GOOGLE_PACKAGE is not installed in this emulator image."
  exit 1
fi

echo
echo "=== Manual Google sign-in window ==="
WAIT_SECONDS="${SCREEN_WAIT_SECONDS:-1200}"
echo "The Android screen is available through the temporary browser link printed earlier in this job's logs."
echo "Open that link, enter the VNC password, and complete Google sign-in in the Google app."
echo "Do not share the screen link or password with anyone."
echo "Automation will continue automatically after ${WAIT_SECONDS} seconds."
for remaining in $(seq "$WAIT_SECONDS" -1 1); do
  if (( remaining % 60 == 0 )); then
    echo "Sign-in time remaining: $((remaining / 60)) minute(s)"
  fi
  sleep 1
done
echo "Manual sign-in window ended. Continuing Google app automation."
python -u sharegoogle2.py
