import { expect, test } from "bun:test";
import sample from "../../../docs/fixtures/distribution.json";
import { issuedPackage, packageTokens, responseFailure } from "../../src/api";
import {
  tags,
  assets,
  packageDetail,
  attachments,
  release,
  file,
  filename,
  maxSize,
} from "../../src/distribution";
import { returnTarget, signIn } from "../../src/routes";
import { prepare, uploadHeader, verify } from "../../src/transfer";

test("distribution routes round trip local sign-in without loosening child paths", () => {
  for (const suffix of [
    "tags",
    "releases",
    "releases/8",
    "releases/new",
    "packages",
    "packages/9",
    "packages/new",
  ]) {
    const pathname = "/repos/7/" + suffix;
    const search = "?name=build%2Fv1&path=README&view=blob&oid=" + sample.tag.oid;
    expect(returnTarget(signIn({ pathname, search }).slice(6))).toBe(pathname + search);
  }
  for (const suffix of ["tags/new", "packages/0", "releases/00", "packages/../new", "tags/9"]) {
    expect(returnTarget("?next=/repos/7/" + suffix)).toBe("/");
  }
});
test("schemas distinguish dedicated scopes, raw tag IDs, nested file IDs and withdrawn metadata", () => {
  expect<unknown>(tags.parse(sample.tags)).toEqual(sample.tags);
  expect<unknown>(release.parse(sample.missing_source)).toEqual(sample.missing_source);
  expect<unknown>(assets.parse(sample.assets)).toEqual(sample.assets);
  expect<unknown>(file.parse(sample.withdrawn_asset)).toEqual(sample.withdrawn_asset);
  expect<unknown>(attachments.parse(sample.attachments)).toEqual(sample.attachments);
  expect<unknown>(packageDetail.parse(sample.package).file.id).toBe(53);
  expect<unknown>(packageTokens.parse(sample.package_tokens)).toEqual(sample.package_tokens);
  expect<unknown>(issuedPackage.parse(sample.created_package_token)).toEqual(
    sample.created_package_token,
  );
  expect(issuedPackage.safeParse({ ...sample.created_package_token, scope: "write" }).success).toBe(
    false,
  );
  for (const bad of [
    { size: 0 },
    { size: maxSize + 1 },
    { sha256: "abc" },
    { media: "svg" },
    { filename: "../name" },
    { removed_at: undefined },
  ]) {
    expect(file.safeParse({ ...sample.asset, ...bad }).success).toBe(false);
  }
});
test("credential failures mask details even for package pagination and child operations", () => {
  for (const suffix of ["", "?before=9", "/7/revoke", "/1/other"]) {
    for (const code of ["invalid_password", "unknown", "forbidden"]) {
      const problem = responseFailure(
        "/account/package-tokens" + suffix,
        new Response(null, { status: 403 }),
        { code, detail: "private value" },
        true,
      );
      expect(problem.message).not.toContain("private value");
    }
  }
});
test("immutable uploads use unpadded UTF-8 metadata and validate real byte limits", async () => {
  expect(uploadHeader(sample.upload)).toBe(sample.upload_header);
  expect(uploadHeader(sample.package_upload)).toBe(sample.package_upload_header);
  const ref = "測".repeat(340);
  expect(
    JSON.parse(Buffer.from(uploadHeader({ ...sample.package_upload, ref }), "base64url").toString())
      .ref,
  ).toBe(ref);
  expect(() => uploadHeader({ ref: "a".repeat(3072) })).toThrow();
  for (const value of ["a", "x 2.0.bin", "a".repeat(120)]) expect(filename.test(value)).toBe(true);
  for (const value of ["", "a.", "a ", ".dot", "a/b", "a".repeat(121), "a\n"])
    expect(filename.test(value)).toBe(false);
  const bytes = new File(["abc"], "x");
  const upload = await prepare(bytes, { filename: "x" });
  expect(JSON.parse(Buffer.from(upload.header, "base64url").toString())).toEqual({
    filename: "x",
    size: "3",
    sha256: sample.asset.sha256,
  });
  for (const size of [0, maxSize + 1])
    await expect(prepare(new File([new Uint8Array(size)], "x"), {})).rejects.toThrow();
  expect((await prepare(new File([new Uint8Array(maxSize)], "x"), {})).bytes.byteLength).toBe(
    maxSize,
  );
});
test("downloads reject partial, oversized, mislabeled and corrupt data before exposing bytes", async () => {
  const info = file.parse(sample.asset);
  const headers = {
    "Content-Type": "application/octet-stream",
    "Content-Length": "3",
    "X-Content-SHA256": info.sha256,
  };
  for (const response of [
    new Response("ab", { headers }),
    new Response("abcd", { headers }),
    new Response("bad", { headers }),
    new Response("abc", { headers: { ...headers, "Content-Length": "2" } }),
    new Response("abc", { headers: { ...headers, "X-Content-SHA256": "0".repeat(64) } }),
    new Response("abc", { headers: { ...headers, "Content-Type": "image/png" } }),
    new Response("abc", { status: 206, headers }),
  ])
    await expect(verify(response, info, () => {})).rejects.toThrow();
  let cancelled = false;
  const stream = new ReadableStream({
    pull(c) {
      c.enqueue(new Uint8Array(4));
    },
    cancel() {
      cancelled = true;
    },
  });
  await expect(verify(new Response(stream, { headers }), info, () => {})).rejects.toThrow();
  expect(cancelled).toBe(true);
  expect(
    new TextDecoder().decode(await verify(new Response("abc", { headers }), info, () => {})),
  ).toBe("abc");
});
