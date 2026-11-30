# Release checklist

Prepared 2026-11-30. Everything below was verified against the working tree at
that point.

## 1. Privacy audit (done)

| Check | Result |
|---|---|
| Personal names / accounts / emails in tracked files | none |
| Home-directory absolute paths | none (`REVIEW-2026-11-27.md` used `/Users/<name>/…`, now `~/Developers/GestureGallery`) |
| API keys / tokens / passwords | none |
| Host names / IPs / private ports | none |
| Which apps the author uses | only the public bundle IDs that *ship as example profiles* (Safari, Chrome, Photoshop, CAD viewer, Cherry Studio). Recorded test cases carry no foreground-app metadata. |
| Real hand recordings | `tests/cases/real-*.jsonl` — 11 segments × 36 frames of the author's own hand landmarks, published deliberately so the tuning is reproducible. No images, no video, no identifiable biometric data beyond 21 2-D joint positions per frame. |

To re-run the audit (put your own username in the first alternative):

```bash
git ls-files | xargs grep -nE '/Users/[A-Za-z]+|sk-[a-z0-9]{10,}|ghp_|AKIA|api[_-]?key\s*=' || echo clean
# 另外再搜一遍你自己的姓名/邮箱/旧账号名 —— 这些不该出现在公开文件里
```

> Note: the **local git history** still contains the original absolute path in
> the first commit. That is why the public repo should start from a squashed
> commit (see §4) rather than pushing this history verbatim.

## 2. Licensing (done)

* `LICENSE` — MIT, for this repository's code.
* `NOTICE.md` — credits OpenNI2 / Orbbec (Apache-2.0), the
  `2urn/orbbec-astra-apple-silicon` project the build script derives from,
  and MediaPipe.
* `THIRD-PARTY-LICENSES/Apache-2.0.txt` — full license text, required because
  `astra_depth/dist/` ships prebuilt OpenNI2 dylibs.

## 3. What must not be committed

``.gitignore` already excludes: `.venv/`, `astra_depth/.venv/`, `/build/`,
`/dist/`, `__pycache__/`, `.DS_Store`. Keep it that way — `dist/` is 285 MB.

## 4. Publishing as a clean initial commit

The local history is a development log (good for you, noisy for a public repo,
and it carries the old absolute path). Recommended:

```bash
# from the working tree, create a single-commit public branch
git checkout --orphan public
git add -A
git commit -m "GestureGallery: gesture control for macOS with a depth gate"

# push that branch to a fresh remote
git remote add public git@github.com:zhang2001b-droid/GestureGallery.git
git push public public:main
```

The `main` branch keeps the full history locally; `public` is what the world
sees. Nothing is lost.

## 5. Before pressing "publish"

- [ ] Add a 20–30 s screen recording / GIF at the top of `README.md`
      (gesture → visible effect is worth more than any paragraph).
- [x] Clone URL and push remote point at `zhang2001b-droid/GestureGallery`.
- [ ] Decide the LICENSE copyright line (currently
      "GestureGallery contributors"; put your name here if you prefer).
- [ ] Add repository topics: `macos`, `gesture-control`, `mediapipe`,
      `opencv`, `accessibility`, `depth-camera`, `openni2`.
- [ ] Turn on Issues, and write the support policy you can live with
      ("best effort, may take weeks" is a perfectly good one).
- [ ] Confirm the CI workflow passes on the first push (macOS runner, ~3 min).

## 6. Known gaps, stated honestly

* Apple Silicon only in practice; Intel untested.
* Astra Pro is discontinued — the depth path needs a second-hand unit, or
  swapping `astra_depth.py` for another sensor.
* `Controller.update()` / `Engine.run()` are large functions; see
  `REVIEW-2026-11-27.md` for the decomposition plan.
