# M0 action dependency inventory

[`inventory.json`](inventory.json) lists every npm package that the lockfiles of the four pinned actions resolve for production use. That is 225 distinct `name@version` entries: checkout 30, upload-artifact 159, download-artifact 144 and cache 66. For each entry it records the registry tarball SHA-256, the `license` field from the tarball's own `package.json` and the SHA-256 of each license or notice file in the tarball.

The action pins live only in [`../compatibility/manifest.json`](../compatibility/manifest.json) under `action_pins`. The verifier reads each commit, tree and `package_lock_sha256` from there. This directory vendors no package or action code, and the inventory does not clear anything for redistribution. Licenses and gaps are listed below.

The integration owner maintains the M0 pins. This inventory was recorded on 2026-12-13. Review each new pin and regenerate the inventory if its dependency records change. A different commit with the same lockfile can pass this check. Review the new action bundle and its notices separately.

## How the entries were selected and checked

- Selection: every `packages` entry of the pinned `package-lock.json` except the root and entries marked `dev`. Optional entries count as well (`@pkgjs/parseargs@0.11.0` and `bare-events@2.2.2` in upload and download). An entry's name is its `name` field, which covers the npm aliases `string-width-cjs`, `strip-ansi-cjs` and `wrap-ansi-cjs`, otherwise the path after the last `node_modules/`.
- Fetch targets: every `resolved` URL had to equal `https://registry.npmjs.org/<name>/-/<basename>-<version>.tgz`. The verifier rejects anything else. Tarballs were fetched once over HTTPS with redirects disabled and a size limit. Nothing was installed, extracted to disk or executed.
- Each tarball matched every `integrity` value that any of the four locks gives for it. Its `package.json` name and version matched the entry.
- Two independent acquisitions agree. The integration owner and this inventory each downloaded and hashed all 225 tarballs. The SHA-256 of the sorted UTF-8 lines `name@version tarball_sha256\n` is `481cbc956d978c7d29f8d01d7b4ba016c2ab624cafaa020ec37a2a33d97974a2` in both. Licenses and top-level notice digests also agree. This inventory additionally records nested notice files.
- Notice files are files at any depth whose basename starts with `license`, `licence`, `copying`, `copyright` or `notice`. A README that contains license text does not count. That case is listed under gaps instead.

## Licenses

| `license` field | Packages | What redistribution has to carry |
| --- | --- | --- |
| [`MIT`](https://spdx.org/licenses/MIT.html) | 176 | Copyright and permission notice |
| [`ISC`](https://spdx.org/licenses/ISC.html) | 22 | Copyright and permission notice |
| [`Apache-2.0`](https://www.apache.org/licenses/LICENSE-2.0) | 12 | Include the license. Preserve applicable notices and mark modified files. None of the 12 tarballs has a `NOTICE` file. |
| `(Apache-2.0 AND BSD-3-Clause)` | 3 (`@protobuf-ts/plugin-framework@2.9.4`, `@protobuf-ts/runtime@2.9.4`, `@protobuf-ts/runtime@2.11.1`) | Both licenses apply |
| [`0BSD`](https://spdx.org/licenses/0BSD.html) | 5 (`tslib`) | No notice requirement. The tarballs still ship `LICENSE.txt` and `CopyrightNotice.txt`. |
| [`BlueOak-1.0.0`](https://blueoakcouncil.org/license/1.0.0) | 2 (`jackspeak@2.3.6`, `path-scurry@1.10.2`) | License text or a link to it |
| `MIT/X11` | 2 (`chainsaw@0.1.0`, `traverse@0.3.9`) | [MIT](https://spdx.org/licenses/MIT.html) and [X11](https://spdx.org/licenses/X11.html) have distinct texts. Review the actual notices before distribution. |
| [`BSD-3-Clause`](https://spdx.org/licenses/BSD-3-Clause.html), [`BSD-2-Clause`](https://spdx.org/licenses/BSD-2-Clause.html) | 1 each for `ieee754@1.2.1` and `webidl-conversions@3.0.1` | Copyright notice, conditions and disclaimer |
| none | 1 (`buffers@0.1.1`) | Unresolved. See below. |

The actions' own MIT license covers the action source. It does not license this transitive code. Upstream's `.licenses/npm/*.dep.yml` records do not track the locks exactly. Comparing exact `name@version` pairs, upload has 6 lock entries without a record and 23 records not in its lock. Download has 55 without a record and 44 extra records. Cache has 3 without a record, the three `form-data` versions. Checkout matches. None of the action trees ships a third-party license file in `dist/`.

## Gaps

These items prevent treating the dependency set as cleared for redistribution.

1. **`buffers@0.1.1` has no license grant in the published package.** Upload and download both list it. Its `package.json` has no `license` field and the tarball has no license file. Upstream's own record, `.licenses/npm/buffers.dep.yml`, says `license: none`. The bundles redistribute its code: all 7057 bytes of its `index.js` (SHA-256 `97801e296ba5f3c32242f647e1daac5917e300367fed7935ab1e62f40adb1b8a`) appear verbatim, once each, in upload's `dist/upload/index.js` and `dist/merge/index.js` and in download's `dist/index.js`.
   - Evidence: commit [`1b745ee35d33eb166e15ef1866073a07c6d7de87`](https://github.com/bitpay/node-buffers/commit/1b745ee35d33eb166e15ef1866073a07c6d7de87), authored and committed 2012-04-03 by "James Halliday <mail@substack.net>", the author named in the published `package.json`. Its message is `license`, and it adds `"license" : "MIT/X11"` to `package.json` and "license / MIT/X11" to the README. At that commit, `index.js` is byte-identical to the published file and `package.json` still says version 0.1.1.
   - Limits of that evidence: the commit is unsigned. The author identity comes from Git metadata. It is reachable through the `bitpay/node-buffers` fork (parent `TooTallNate/node-buffers`), and the original `substack/node-buffers` repository returned 404 on 2026-12-13. "MIT/X11" is a declaration without license text or a copyright line.
   - Inference, not a finding: the author meant the published 0.1.1 code to be MIT. Redistribution still needs a decision by the maintenance owner, with legal review if required, and a notice text to ship.
2. **Six packages ship no license or notice file** (`notice-missing` in the inventory): `buffers@0.1.1`, `binary@0.3.0` (MIT, README says "MIT"), `chainsaw@0.1.0` (MIT/X11), `eastasianwidth@0.2.0` (MIT), `isarray@1.0.0` (MIT) and `tr46@0.0.3` (MIT). All except `tr46` are used only by upload and download. `tr46` is also in cache. MIT requires the copyright and permission notice to accompany copies, and these tarballs give none to copy. `isarray`'s `README.md` (SHA-256 `ff138e683771b187f3629c383db72ee7d632009010a36d08e18e8d2a34222ec7`) contains the full MIT text with "Copyright (c) 2013 Julian Gruber", so a notice exists but outside a license file. For the other five, the notice text would have to come from somewhere else, such as the upstream repository at the matching version. That source has not been checked.
3. **Nested notices.** `@fastify/busboy` 2.1.0 and 2.1.1 carry `deps/dicer/LICENSE`, and `undici` 5.28.4 and 5.29.0 carry `lib/fetch/LICENSE` for embedded third-party code. Redistribution has to keep both the top-level and the nested notices.
4. **SHA-1-only lock pins.** Upload and download pin `balanced-match@1.0.0`, `isexe@2.0.0`, `once@1.4.0` and `wrappy@1.0.2` only by SHA-1. Cache pins `asynckit@0.4.0`, `concat-map@0.0.1`, `delayed-stream@1.0.0`, `tr46@0.0.3`, `webidl-conversions@3.0.1` and `whatwg-url@5.0.0` the same way (`sha1_only_in`). The recorded tarball SHA-256 is the stronger pin. `once`, `wrappy`, `asynckit`, `concat-map`, `delayed-stream`, `tr46`, `webidl-conversions` and `whatwg-url` also have a SHA-512 value in another pinned lock, and both values matched the same bytes. `balanced-match@1.0.0` and `isexe@2.0.0` have no SHA-512 in any of the four locks.
5. **The inventory over-approximates what is shipped.** It lists lock entries, not the modules that ncc compiled into each `dist/` bundle. Some entries are probably build-time only, such as the 9.6 MB `typescript@3.9.10` that upload and download pull in through the `@protobuf-ts/plugin` code generator. Reachability was not analyzed, so no entry may be dropped on that basis.
6. **Not covered:** npm registry signatures and provenance attestations, the Node runtime (the plan uses Node 24 for actions declaring `node20`), the candidate engines, Arch packages, container images and anything else outside the four lockfiles.

## Verify

The verifier uses only Python's standard library and Git. It reads the manifest and the inventory, and it never downloads anything. Run it from the repository root. On FirstpickEOS, prefix each command with `t3-build` and keep scratch under its `TMPDIR`.

1. Create one Git repository per pin, named `<commit>.git`, containing the pinned commit. This uses the `repository` and `commit` from `action_pins`:

   ```sh
   pins=$(mktemp -d) && (
     set -e
     python3 -I -c 'import json; [print(v["repository"], v["commit"]) for v in json.load(open("tests/actions/compatibility/manifest.json"))["action_pins"].values()]' > "$pins/sources"
     while read -r repo commit; do
       git init -q --bare "$pins/$commit.git"
       git -C "$pins/$commit.git" fetch -q --depth 1 "$repo" "$commit"
     done < "$pins/sources"
   )
   ```

   An existing read-only cache with the same layout works too.

2. Check the locks against the manifest and the inventory: lock digests, trees, `resolved` URLs, the package set, action membership, SHA-1-only pins, flags and the aggregate digest.

   ```sh
   python3 -I -B tests/actions/dependencies/verify.py --pins "$pins"
   ```

3. Optionally check the tarballs as well: all lock integrity values, tarball SHA-256, `package.json` identity and license, and notice file digests. `--urls` prints the 225 file names and registry URLs, which have already passed the URL check. Fetch them into an empty directory:

   ```sh
   (
     set -e
     tgz=$(mktemp -d)
     python3 -I -B tests/actions/dependencies/verify.py --pins "$pins" --urls > "$tgz/urls"
     while read -r file url; do
       curl -q -fsS --proto =https --max-redirs 0 --max-time 60 --max-filesize 20000000 -o "$tgz/$file" "$url"
     done < "$tgz/urls"
     python3 -I -B tests/actions/dependencies/verify.py --pins "$pins" --tarballs "$tgz"
   )
   ```

   The download is about 20 MB. Tarballs are read in memory and never extracted.

   Each tarball must match every lock integrity value and its inventory SHA-256 before it is decompressed. An archive that fails a hash check is reported with "package.json and notice files not verified" and is not opened. A matching archive is then read once, front to back, with these limits from `Limits` in `verify.py`:

   | Limit | Default | Largest of the 225 pinned archives |
   | --- | --- | --- |
   | Compressed size | 64 MiB | 9.6 MB (`typescript@3.9.10`) |
   | Expanded size, headers included | 128 MiB | 54.3 MB |
   | Members, directories included | 4096 | 1054 |
   | `package.json` size | 256 KiB | 7.9 KB |

   An archive over a limit is refused at the point it exceeds it. Only regular files count for the layout checks. They must sit under exactly one top-level directory, which does not have to be named `package`: `@types/node` uses `node` and `node v16.18`. The verifier reports every regular file outside a top-level directory or with an empty, `.` or `..` path segment, more or fewer than one `<root>/package.json`, a `package.json` that is not a JSON object, and a notice path that appears twice. When the layout is ambiguous, it says the notice files were not verified instead of comparing them. Symlinks and other non-regular entries are not followed or checked.

4. Check that changed inputs are rejected. The tests use a synthetic lock and tarball and need neither network nor the pin cache:

   ```sh
   python3 -I -B -m unittest discover -s tests/actions/dependencies
   ```

   They cover a changed tarball byte, a changed notice text with and without matching hashes, a changed record field, a stale aggregate, an extra package, a lock digest that differs from the manifest and a `resolved` URL outside the registry. Synthetic archives with small limits cover each archive limit, a hash failure that must not be decompressed, a valid root not named `package` with a nested notice, and the ambiguous layouts listed above.
