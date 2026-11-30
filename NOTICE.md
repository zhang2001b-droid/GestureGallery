# Third-party notices

GestureGallery links against, bundles, or is derived from the following
projects. Their licenses apply to those components; this repository's own
code is MIT (see LICENSE).

## OpenNI2 / OpenNI 2 SDK

- Files: `astra_depth/dist/` (prebuilt arm64 dylibs, headers), and the
  `astra_depth/patches/` diffs which modify OpenNI2 sources.
- Copyright: PrimeSense Ltd. / Orbbec 3D Technology, Inc.
- License: Apache License 2.0 — full text in
  [`THIRD-PARTY-LICENSES/Apache-2.0.txt`](THIRD-PARTY-LICENSES/Apache-2.0.txt).

## 2urn/orbbec-astra-apple-silicon

- Used as the basis for `astra_depth/build_openni2.sh` (Apple Silicon build
  of OpenNI2 + the PS1080 driver) and the device-table patch.
- Upstream: https://github.com/2urn/orbbec-astra-apple-silicon
- License: Apache License 2.0.
- Local modifications are documented at the top of `build_openni2.sh`
  (codeload fetch instead of `git clone`, Homebrew libusb, and adding the
  `2BC5:0403` product ID for the Astra Pro).

## MediaPipe

- Used for hand landmark inference.
- License: Apache License 2.0.

## OpenCV, NumPy, PyObjC, PyInstaller

- Runtime and build dependencies, each under its own license (Apache 2.0 /
  BSD-3-Clause / MIT).
- When building the macOS app bundle, PyInstaller collects these packages;
  the resulting `.app` redistributes them, so the corresponding license
  files are carried inside the bundle by the packaging step.
