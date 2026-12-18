# GitHub Worker build and package check, 14 December 2026

The pinned GitHub Worker compiled offline for Linux x64. All 233 third-party files in its runtime dependency list matched the corresponding archives. The four project assemblies differed from the release. This was a compile check of upstream source. No Worker job or guest ran.

## Launch boundary

The [action runner](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/Runner.Worker/ActionRunner.cs#L139-L172) selects the default step host outside job containers. Both the [shell handler](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/Runner.Worker/Handlers/ScriptHandler.cs#L331-L357) and [Node handler](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/Runner.Worker/Handlers/NodeScriptActionHandler.cs#L156-L194) send the process request through [DefaultStepHost](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/Runner.Worker/Handlers/StepHost.cs#L44-L100). [Composite steps](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/Runner.Worker/Handlers/CompositeActionHandler.cs#L138-L148) use nested action runners. This gives the experiment a common place to observe the supported launches.

The Worker [initializes command files](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/Runner.Worker/FileCommandManager.cs#L42-L90) and [processes them after the handler returns](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/Runner.Worker/ActionRunner.cs#L276-L283). The Node handler can return on a completion notification while a process is still active. The adapter has to reconcile both the Worker lifecycle and the independent wait before accepting effects or advancing. Container actions, job containers and service setup have separate launch paths. None is covered by inspecting the default host.

## Inputs

The [release and source pins](../pins.json) identify runner 2.339.0 and commit `75697f7df6b1104a47f8109b276e38f700fd921f`. The archive had 142,719,199 bytes and matched the recorded SHA-256. The [SDK pin](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/global.json) selects 8.0.428. The Linux x64 SDK archive matched SHA-512 `33212bb99a2bf003973d41106c7e8fe94208a12958ff601d4a476be379403c85a7dc9183a6ec64dfb44ded7102965be09f35add1758e68e9251bae7891d7b7bf` in [Microsoft's release metadata](https://builds.dotnet.microsoft.com/dotnet/release-metadata/8.0/releases.json).

The [library inventory](runner-libraries.jsonl) selects 148 entries with `worker=true` and `type=package`. For each identity and version, the corresponding [NuGet archive](https://learn.microsoft.com/en-us/nuget/api/package-base-address-resource#download-package-content) matched the package identity and the SHA-512 content hash in the released `Runner.Worker.deps.json`. NuGet.Packaging 6.11.2.1 computed these with [PackageArchiveReader.GetContentHash](https://github.com/NuGet/NuGet.Client/blob/dev/src/NuGet.Core/NuGet.Packaging/PackageArchiveReader.cs). The raw SHA-512 of the signed archive differed from its content hash in all 148 cases.

The SDK required two additional archives. Each matched its NuGet catalog size and SHA-512.

| Linux x64 runtime pack | Archive SHA-256 |
| --- | --- |
| [Microsoft.NETCore.App 8.0.34](https://api.nuget.org/v3/catalog0/data/2026.11.10.14.39.39/microsoft.netcore.app.runtime.linux-x64.8.0.34.json) | `81824147c1108dadc4f848a297c495119c5142ab7143f436ae8ed8e0092227d5` |
| [Microsoft.AspNetCore.App 8.0.34](https://api.nuget.org/v3/catalog0/data/2026.11.10.15.04.31/microsoft.aspnetcore.app.runtime.linux-x64.8.0.34.json) | `e4cce27e014a363d954f8a9c04de31dd494e1f882ec2862410b844582c88ffb4` |

With the lowercase filenames in a single directory, `LC_ALL=C bash -c 'sha256sum *.nupkg | sha256sum'` returned `df2424b8ba1eb56d8ccccb88939d0c2d7e2e5efe88da0b6d5872d9f284ce011b` for all 150 archives. [NuGet verification](https://learn.microsoft.com/en-us/dotnet/core/tools/dotnet-nuget-verify) accepted each archive with certificate revocation checks in offline mode. That establishes no current online revocation status.

## Offline build

Use a disposable copy of the pinned source, the verified SDK and an empty package cache. The commands below assume the working directory is the source's `src` directory, `feed` is the absolute archive directory and `scratch` is a private disposable directory. The original check used the host build launcher, a 90-second limit per operation and disabled build servers.

```sh
set -eu
export DOTNET_CLI_HOME="$scratch" NUGET_PACKAGES="$scratch/packages"
export DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE=1
export NUGET_CERT_REVOCATION_MODE=offline
dotnet nuget verify --all "$feed"/*.nupkg
set -- Runner.Worker/Runner.Worker.csproj --runtime linux-x64 --disable-build-servers \
  -p:RuntimeIdentifiers=linux-x64 -p:Version=2.339.0 -p:Configuration=Release \
  -p:PackageRuntime=linux-x64 -m:2
dotnet restore "$@" --source "$feed" --use-lock-file
dotnet build "$@" --no-restore -p:UseSharedCompilation=false
```

The first restore without the ASP.NET Core runtime pack failed with NU1101. With both packs present, all four projects restored. The build took 43.55 seconds and returned zero errors and 40 warnings. Eight packages at 11.0.1 reported that they do not support the net8.0 target. They were Microsoft.Bcl.Cryptography, System.Diagnostics.EventLog, System.Formats.Asn1, System.Security.Cryptography.Pkcs, System.Security.Cryptography.ProtectedData, System.ServiceProcess.ServiceController, System.Text.Encoding.CodePages and System.Threading.Channels. [Microsoft lists .NET 8 as out of support](https://dotnet.microsoft.com/en-us/platform/support/policy/dotnet-core). Runtime selection remains open for production.

## What matched

The build resolved the same 148 package versions and content hashes as the release. For each asset in the Linux target of `Runner.Worker.deps.json`, the check compared the release archive with the extracted runner. All 237 files matched. The 44 package assemblies, 13 localized resources and 176 runtime pack files also matched their individual packages and the local build. The standalone SDK's shared runtime is a different comparison source. Use the runtime pack for this check.

The local build gave all four projects version 2.339.0. The release lists version 1.0.0 for three referenced projects. The direct build also leaves the upstream [build constants](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/Runner.Sdk/BuildConstants.cs) at their defaults because it omits the [release layout target](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/dir.proj#L3-L31). These differences limit reproducibility. The local assemblies were discarded.

Of the 148 package manifests, 47 declare MIT by expression, two reference included license files and 99 supply a URL. Among the 44 packages with runtime assemblies, 40 declare MIT by expression. Apache.Arrow and Microsoft.AspNet.WebApi.Client point to files. Minimatch and YamlDotNet.Signed supply URLs. These counts describe metadata. Notice obligations, redistribution rights and maintenance ownership remain open under [M0 check 6](../../../../../plans/planned/github-actions.md#m0-one-authorized-job).
