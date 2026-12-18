import re

from django.urls import path, re_path

from . import (
    accounts,
    advice,
    api,
    appearance,
    artifacts,
    automation,
    catalog,
    code_search,
    collaboration,
    community,
    contributions,
    discovery,
    distribution,
    forks,
    http,
    integrations,
    issues,
    landing,
    library,
    membership,
    projects,
    proposals,
    threads,
    transport,
)
from .access import SLUG
from .actions import artifact_rpc, cache_rpc, oidc, source_lfs_transport, source_transport
from .actions import compat_api as actions_compat
from .actions import environments as actions_environments
from .actions import git_compat as actions_git
from .actions import twirp as actions_twirp
from .actions import variables as actions_variables
from .actions import views as actions
from .collaboration import ID
from .mirrors import views as mirrors
from .spaces import files as space_files
from .spaces import modes
from .spaces import plans as space_plans
from .spaces import pulls as space_pulls
from .spaces import views as spaces

handler400 = http.bad_request
handler404 = http.not_found
handler500 = http.failure

REPO = rf"^api/v1/repos/(?P<pk>{ID})"
PULL = rf"{REPO}/pulls/(?P<number>{ID})"
DISCUSSION = rf"{REPO}/discussions/(?P<number>{ID})"
ISSUE = rf"{REPO}/issues/(?P<number>{ID})"
THREAD = rf"{PULL}/threads/(?P<thread_id>{ID})"

ATTACHMENTS = rf"{REPO}/(?P<root>issue|pull)s/(?P<number>{ID})/attachments"
RELEASE = rf"{REPO}/releases/(?P<release_id>{ID})"
FILE = rf"/(?P<file_id>{ID})(?P<content>/content)?\Z"

INTEGRATIONS = REPO + "/integrations"
CONTRIBUTION = INTEGRATIONS + rf"/contributions/(?P<contribution_id>{ID})"
DELIVERY = INTEGRATIONS + rf"/deliveries/(?P<delivery_id>{ID})"
AUTO = REPO + "/automation"
FLOW = AUTO + rf"/workflows/(?P<workflow_id>{ID})"
RUN = AUTO + rf"/runs/(?P<run_id>{ID})"
ACTIONS = REPO + "/actions"
ACTION_SOURCE = ACTIONS + rf"/source-approvals/(?P<approval_id>{ID})"
ACTION_POLICY = ACTIONS + rf"/(?P<policy_id>{ID})"
ACTION_RUN = ACTIONS + rf"/runs/(?P<run_id>{ID})"
ACTION_VARIABLE = ACTIONS + rf"/variables/(?P<name>{actions_variables.ROUTE_NAME})"
ACTION_ENVIRONMENT = ACTIONS + rf"/environments/(?P<name>{actions_environments.ROUTE_NAME})"
ACTION_ENVIRONMENT_VARIABLE = ACTION_ENVIRONMENT + rf"/variables/(?P<variable>{actions_variables.ROUTE_NAME})"
ACTION_SECRET = ACTIONS + rf"/secrets/(?P<name>{actions_variables.ROUTE_NAME})"
ACTION_ENVIRONMENT_SECRET = ACTION_ENVIRONMENT + rf"/secrets/(?P<secret>{actions_variables.ROUTE_NAME})"

SPACE = REPO + rf"/spaces/(?P<name>{SLUG})"
urlpatterns = [
    re_path(
        rf"^git/spaces/(?P<pk>{ID})/(?P<name>[0-9a-f]{{32}})\.git/(?P<endpoint>info/refs|git-upload-pack|git-receive-pack)\Z",
        transport.remote,
    ),
    path("api/v1/repositories", modes.create),
    re_path(REPO + r"/mode\Z", spaces.mode),
    re_path(REPO + r"/spaces\Z", spaces.collection),
    re_path(REPO + r"/space-preview\Z", space_plans.preview),
    re_path(REPO + r"/space-confirm\Z", space_plans.confirm),
    re_path(REPO + rf"/space-plans/(?P<name>{SLUG})\Z", space_plans.detail),
    re_path(SPACE + r"\Z", spaces.detail),
    re_path(SPACE + r"/(?P<view>audit|status)\Z", spaces.activity),
    re_path(SPACE + r"/(?P<view>branches|tree|blob)\Z", spaces.code),
    re_path(SPACE + r"/tokens\Z", spaces.issue),
    re_path(SPACE + rf"/tokens/(?P<token_id>{ID})/revoke\Z", spaces.revoke),
    re_path(SPACE + r"/artifacts\Z", artifacts.space_listing),
    re_path(SPACE + r"/artifacts" + FILE, artifacts.space_detail),
    re_path(SPACE + r"/files\Z", space_files.collection),
    re_path(SPACE + r"/files" + FILE, space_files.detail),
    re_path(SPACE + rf"/files/(?P<file_id>{ID})/withdraw\Z", space_files.withdraw),
    re_path(SPACE + r"/pulls\Z", space_pulls.collection),
    re_path(SPACE + rf"/pulls/(?P<number>{ID})\Z", space_pulls.detail),
    re_path(SPACE + rf"/pulls/(?P<number>{ID})/actions\Z", space_pulls.actions),
    path("api/v1/schema", catalog.schema),
    path("api/v1/community-inbox", community.inbox),
    re_path(REPO + r"/community\Z", community.settings),
    re_path(REPO + r"/discussions\Z", community.discussions),
    re_path(DISCUSSION + r"\Z", community.detail),
    re_path(DISCUSSION + r"/answer\Z", community.answer),
    re_path(DISCUSSION + r"/replies\Z", community.replies),
    re_path(DISCUSSION + r"/(?P<action>state|moderate)\Z", community.control),
    re_path(REPO + r"/fork-sources\Z", proposals.picker),
    re_path(REPO + r"/fork-preview\Z", proposals.preview),
    re_path(REPO + r"/fork-pulls\Z", proposals.publish),
    re_path(PULL + r"/fork-revisions\Z", proposals.publish),
    path("api/v1/account/identity", accounts.identity),
    re_path(REPO + r"/advice-policy\Z", advice.policy),
    re_path(PULL + r"/advice-preview\Z", advice.preview),
    re_path(PULL + r"/advice\Z", advice.entries),
    re_path(REPO + r"/mirrors\Z", mirrors.collection),
    re_path(
        REPO
        + rf"/mirrors/(?P<mirror_id>{ID})/(?P<action>approve|reconnect|preview|sync|pause|remove)\Z",
        mirrors.actions,
    ),
    re_path(INTEGRATIONS + r"/extensions\Z", integrations.extensions),
    re_path(INTEGRATIONS + r"/hooks\Z", integrations.hooks),
    re_path(INTEGRATIONS + rf"/hooks/(?P<hook_id>{ID})/remove\Z", integrations.remove),
    re_path(INTEGRATIONS + r"/deliveries\Z", integrations.deliveries),
    re_path(DELIVERY + r"\Z", integrations.deliveries),
    re_path(DELIVERY + r"/retry\Z", integrations.retry),
    re_path(INTEGRATIONS + r"/contribution-policy\Z", contributions.policy),
    re_path(INTEGRATIONS + r"/contributions\Z", contributions.submissions),
    re_path(CONTRIBUTION + r"\Z", contributions.detail),
    re_path(CONTRIBUTION + r"/decide\Z", contributions.decide),
    re_path(ISSUE + r"/automation\Z", contributions.attribution, {"kind": "issue"}),
    re_path(PULL + r"/automation\Z", contributions.attribution, {"kind": "pull"}),
    path("api/v1/account/dispatch-tokens", automation.tokens),
    path("api/v1/account/dispatch-tokens/<str:token_id>/revoke", automation.revoke),
    re_path(AUTO + r"/workflows\Z", automation.definitions),
    re_path(AUTO + r"/workflows/validate\Z", automation.validate),
    re_path(FLOW + r"(?P<history>/history)?\Z", automation.definition),
    re_path(FLOW + r"/disable\Z", automation.disable),
    re_path(FLOW + r"/dispatch\Z", automation.dispatch),
    re_path(AUTO + r"/requirements\Z", automation.requirements),
    re_path(AUTO + r"/runs\Z", automation.runs),
    re_path(RUN + r"/artifacts\Z", artifacts.listing),
    re_path(RUN + r"/artifacts" + FILE, artifacts.detail),
    re_path(RUN + rf"/artifacts/(?P<file_id>{ID})/promote\Z", artifacts.promote),
    re_path(RUN + r"(?P<log>/log)?\Z", automation.run),
    re_path(RUN + r"/rerun\Z", automation.rerun),
    re_path(RUN + r"/cancel\Z", automation.cancel),
    re_path(PULL + r"/runs\Z", automation.pull_run),
    re_path(PULL + r"/runner-checks\Z", automation.checks),
    path("api/v1/actions/manifest", actions.capabilities),
    path("api/v1/actions/supervisor/poll", actions.supervisor_poll),
    path("api/v1/actions/supervisor/claims/<str:claim_id>/permit", actions.supervisor_permit),
    path("api/v1/actions/supervisor/claims/<str:claim_id>/heartbeat", actions.supervisor_heartbeat),
    path("api/v1/actions/supervisor/claims/<str:claim_id>/observe", actions.supervisor_observe),
    re_path(ACTIONS + r"\Z", actions.collection),
    re_path(ACTIONS + r"/source-approvals\Z", actions.sources),
    re_path(ACTION_SOURCE + r"/accept\Z", actions.source_accept),
    re_path(ACTION_SOURCE + r"/revoke\Z", actions.source_revoke),
    re_path(ACTIONS + r"/validate\Z", actions.validate),
    re_path(ACTIONS + r"/approve\Z", actions.approve),
    re_path(ACTIONS + r"/events\Z", actions.repo_events),
    re_path(ACTIONS + r"/dispatches\Z", actions.repo_dispatch),
    re_path(ACTIONS + r"/runs\Z", actions.runs),
    re_path(ACTION_RUN + r"\Z", actions.run_detail),
    re_path(ACTION_RUN + r"/graph\Z", actions.run_dependencies),
    re_path(ACTION_RUN + r"/logs\Z", actions.run_logs),
    re_path(ACTION_RUN + r"/cancel\Z", actions.run_cancel),
    re_path(ACTION_RUN + r"/rerun\Z", actions.run_rerun),
    re_path(ACTIONS + r"/caches\Z", actions.caches),
    re_path(ACTIONS + r"/caches/usage\Z", actions.cache_usage),
    re_path(ACTIONS + rf"/caches/(?P<cache_id>{ID})/delete\Z", actions.cache_delete),
    re_path(ACTIONS + r"/variables\Z", actions.variables_list),
    re_path(ACTION_VARIABLE + r"\Z", actions.variable),
    re_path(ACTION_VARIABLE + r"/delete\Z", actions.variable_delete),
    re_path(ACTIONS + r"/environments\Z", actions.environments_list),
    re_path(ACTION_ENVIRONMENT + r"\Z", actions.environment),
    re_path(ACTION_ENVIRONMENT + r"/delete\Z", actions.environment_delete),
    re_path(ACTION_ENVIRONMENT + r"/variables\Z", actions.environment_variables),
    re_path(ACTION_ENVIRONMENT_VARIABLE + r"\Z", actions.environment_variable),
    re_path(ACTION_ENVIRONMENT_VARIABLE + r"/delete\Z", actions.environment_variable_delete),
    re_path(ACTIONS + r"/secrets\Z", actions.secrets_list),
    re_path(ACTION_SECRET + r"\Z", actions.secret),
    re_path(ACTION_SECRET + r"/delete\Z", actions.secret_delete),
    re_path(ACTION_ENVIRONMENT + r"/secrets\Z", actions.environment_secrets),
    re_path(ACTION_ENVIRONMENT_SECRET + r"\Z", actions.environment_secret),
    re_path(ACTION_ENVIRONMENT_SECRET + r"/delete\Z", actions.environment_secret_delete),
    re_path(ACTION_RUN + r"/pending_deployments\Z", actions.pending_deployments),
    re_path(ACTION_RUN + r"/artifacts\Z", actions.run_artifacts),
    re_path(ACTION_RUN + rf"/artifacts/(?P<artifact_id>{ID})/content\Z", actions.run_artifact_content),
    re_path(ACTIONS + r"/deployments\Z", actions.deployments_list),
    re_path(ACTIONS + r"/required_jobs\Z", actions.required_jobs),
    re_path(PULL + r"/required_jobs\Z", actions.pull_required_jobs),
    re_path(PULL + r"/actions/fork_approvals\Z", actions.pull_fork_approvals),
    re_path(ACTIONS + rf"/deployments/(?P<deployment_id>{ID})\Z", actions.deployment_detail),
    re_path(ACTIONS + rf"/deployments/(?P<deployment_id>{ID})/resolve\Z", actions.deployment_resolve),
    re_path(ACTION_RUN + rf"/artifacts/(?P<artifact_id>{ID})/promote\Z", actions.run_artifact_promote),
    re_path(ACTION_POLICY + r"(?P<history>/history)?\Z", actions.detail),
    re_path(ACTION_POLICY + r"/disable\Z", actions.disable),
    re_path(ACTION_POLICY + r"/dispatch\Z", actions.dispatch),
    re_path(ATTACHMENTS + r"\Z", distribution.attachments),
    re_path(ATTACHMENTS + FILE, distribution.file_detail),
    re_path(REPO + r"/branch\Z", distribution.branch),
    re_path(REPO + r"/tags\Z", distribution.tags),
    re_path(REPO + r"/(?P<view>tag)\Z", distribution.tags),
    re_path(REPO + r"/tag/(?P<view>tree|blob)\Z", distribution.tags),
    re_path(REPO + r"/releases\Z", distribution.releases),
    re_path(RELEASE + r"\Z", distribution.release_detail),
    re_path(RELEASE + r"/assets\Z", distribution.assets),
    re_path(RELEASE + "/assets" + FILE, distribution.file_detail),
    re_path(REPO + r"/packages\Z", distribution.packages),
    re_path(REPO + r"/package\Z", distribution.package_detail),
    re_path(
        REPO + rf"/packages/(?P<package_id>{ID})(?P<content>/content)?\Z",
        distribution.package_detail,
    ),
    re_path(r"^api/v1/(?P<action>session|login|logout)\Z", accounts.session),
    path("api/v1/account/tokens", accounts.tokens),
    path("api/v1/account/tokens/<str:token_id>/revoke", accounts.revoke),
    path("api/v1/account/package-tokens", accounts.tokens, {"packages": True}),
    path(
        "api/v1/account/package-tokens/<str:token_id>/revoke", accounts.revoke, {"packages": True}
    ),
    path("api/v1/account/recovery", accounts.recovery),
    path("api/v1/recover", accounts.recover),
    path("api/v1/library", library.library),
    path("api/v1/library/stars", library.library, {"stars": True}),
    path("api/v1/feed", library.feed),
    path("api/v1/recent", library.recent),
    path("api/v1/themes", appearance.themes),
    path("api/v1/account/appearance", appearance.preferences),
    path("api/v1/account/pins", discovery.pins),
    re_path(REPO + r"/overview\Z", distribution.overview),
    path("api/v1/explore", discovery.explore),
    path("api/v1/activity", discovery.activity),
    path("api/v1/search/code", code_search.search),
    path("api/v1/account/profile", discovery.profile),
    path("api/v1/account/forks", forks.pending),
    re_path(rf"^api/v1/account/forks/(?P<target_id>{ID})/cancel\Z", forks.cancel),
    re_path(REPO + r"/forks\Z", forks.create),
    path("api/v1/starred", discovery.starred),
    re_path(
        rf"^api/v1/people/(?P<user>{SLUG})(?:/(?P<view>activity|repos|pins))?\Z", discovery.person
    ),
    re_path(rf"^api/v1/resolve/(?P<owner>{SLUG})/(?P<name>{SLUG})\Z", discovery.resolve),
    re_path(REPO + r"/rename\Z", discovery.rename),
    re_path(REPO + r"/social\Z", discovery.social),
    re_path(REPO + r"/star\Z", discovery.star),
    re_path(REPO + r"/stargazers\Z", discovery.stargazers),
    re_path(REPO + r"/projects\Z", projects.projects),
    re_path(REPO + r"/project-targets\Z", projects.picker),
    re_path(REPO + rf"/projects/(?P<project_id>{ID})\Z", projects.board),
    re_path(REPO + rf"/projects/(?P<project_id>{ID})/items\Z", projects.change),
    re_path(REPO + r"/access\Z", membership.access),
    re_path(REPO + r"/visibility\Z", membership.visibility),
    re_path(REPO + r"/teams\Z", membership.teams),
    re_path(REPO + r"/teams/members\Z", membership.members),
    re_path(REPO + r"/requests\Z", membership.requests),
    re_path(REPO + r"/requests/decision\Z", membership.decision),
    re_path(REPO + r"/audit\Z", membership.audit),
    path("api/v1/repos", api.repos),
    path("api/v1/notifications", collaboration.notifications),
    re_path(
        rf"^api/v1/notifications/(?P<notice_id>{ID})/state\Z", collaboration.notification_state
    ),
    re_path(REPO + r"/search\Z", collaboration.search),
    re_path(REPO + r"/issues\Z", issues.issues),
    re_path(ISSUE + r"\Z", issues.detail),
    re_path(ISSUE + r"/state\Z", issues.state),
    re_path(ISSUE + r"/comments\Z", issues.comments),
    re_path(ISSUE + r"/links\Z", issues.links),
    re_path(REPO + r"/merge-policy\Z", landing.policy),
    re_path(REPO + r"/merges\Z", landing.history),
    re_path(REPO + rf"/merges/(?P<attempt_id>{ID})\Z", landing.review),
    re_path(REPO + rf"/merges/(?P<attempt_id>{ID})/(?P<action>cancel)\Z", landing.command),
    re_path(PULL + r"/review\Z", landing.review),
    re_path(PULL + r"/reviews\Z", landing.history),
    re_path(PULL + r"/checks\Z", landing.checks),
    re_path(PULL + r"/(?P<action>decisions|state|merge|queue)\Z", landing.command),
    re_path(PULL + r"/issues\Z", issues.pull_issues),
    re_path(PULL + r"/threads\Z", threads.threads),
    re_path(THREAD + r"/state\Z", threads.state),
    re_path(THREAD + r"/replies\Z", threads.replies),
    re_path(REPO + r"(?:/(?P<view>branches|tree|blob))?\Z", api.repository),
    re_path(REPO + r"/pulls\Z", api.pulls),
    re_path(PULL + r"\Z", api.detail),
    re_path(PULL + r"/(?P<view>files|patch)\Z", api.comparison),
    re_path(PULL + r"/comments\Z", api.comments),
    re_path(
        rf"^git/(?P<owner>{SLUG})/(?P<name>{SLUG})\.git/(?P<endpoint>info/refs|git-upload-pack|git-receive-pack)\Z",
        transport.remote,
    ),
    re_path(
        r"^_actions/sources/(?P<source_repo>[1-9][0-9]{0,18})/(?P<source_commit>[0-9a-f]{40})/grant\Z",
        source_transport.issue,
    ),
    re_path(
        r"^_actions/sources/(?P<approval_id>[1-9][0-9]{0,18})/"
        r"(?P<endpoint>archive|snapshot\.git/info/refs|snapshot\.git/git-upload-pack)\Z",
        source_transport.transfer,
    ),
    re_path(
        r"^_actions/sources/(?P<approval_id>[1-9][0-9]{0,18})/"
        r"snapshot\.git/info/lfs/objects/(?P<target>batch|[0-9a-f]{64})\Z",
        source_lfs_transport.transfer,
    ),
    re_path(
        rf"^_actions/git/(?P<owner>{SLUG})/(?P<name>{SLUG})\.git/(?P<endpoint>info/refs|git-upload-pack|git-receive-pack)\Z",
        actions_git.scoped_remote,
    ),
    re_path(
        rf"^_actions/api/v3/repos/(?P<owner>{SLUG})/(?P<name>{SLUG})\Z",
        actions_compat.rest_repo,
    ),
    re_path(
        rf"^_actions/api/v3/repos/(?P<owner>{SLUG})/(?P<name>{SLUG})/git/ref/(?P<ref>.+)\Z",
        actions_compat.rest_git_ref,
    ),
    re_path(
        rf"^_actions/api/v3/repos/(?P<owner>{SLUG})/(?P<name>{SLUG})/commits/(?P<sha>[0-9a-fA-F]+)\Z",
        actions_compat.rest_commit,
    ),
    re_path(
        rf"^_actions/api/v3/repos/(?P<owner>{SLUG})/(?P<name>{SLUG})/pulls\Z",
        actions_compat.rest_pulls,
    ),
    re_path(
        rf"^_actions/api/v3/repos/(?P<owner>{SLUG})/(?P<name>{SLUG})/pulls/(?P<number>{ID})\Z",
        actions_compat.rest_pulls,
    ),
    re_path(
        rf"^_actions/api/v3/repos/(?P<owner>{SLUG})/(?P<name>{SLUG})/actions/runs\Z",
        actions_compat.rest_actions_runs,
    ),
    re_path(
        rf"^_actions/api/v3/repos/(?P<owner>{SLUG})/(?P<name>{SLUG})/actions/runs/(?P<run_id>{ID})\Z",
        actions_compat.rest_actions_runs,
    ),
    re_path(
        rf"^_actions/api/v3/repos/(?P<owner>{SLUG})/(?P<name>{SLUG})/actions/runs/(?P<run_id>{ID})/artifacts\Z",
        actions_compat.rest_actions_runs,
        {"artifacts": True},
    ),
    re_path(
        rf"^_actions/api/v3/repos/(?P<owner>{SLUG})/(?P<name>{SLUG})/actions/artifacts/(?P<artifact_id>{ID})/zip\Z",
        actions_compat.rest_artifact_zip,
    ),
    re_path(
        rf"^_actions/api/v3/repos/(?P<owner>{SLUG})/(?P<name>{SLUG})/deployments/(?P<dep_id>{ID})/statuses\Z",
        actions_compat.rest_deployment_statuses,
    ),
    re_path(r"^_actions/api/v3/(?P<rest>.*)\Z", actions_compat.rest_unsupported),
    path("_actions/graphql", actions_compat.graphql_endpoint),
    path("_actions/oidc/.well-known/openid-configuration", oidc.discovery_view),
    path("_actions/oidc/jwks", oidc.jwks_view),
    path("_actions/runtime/grants/renew", actions_compat.runtime_renew_transfer_grant),
    re_path(
        r"^_actions/runtime/bundles/(?P<digest_hex>[0-9a-f]{64})\Z",
        actions_compat.runtime_bundle_download,
    ),
    path("_actions/runtime/idtoken", oidc.id_token_view),
    re_path(r"^_actions/runtime/blob/(?P<token>[0-9a-f]{32})\Z", artifact_rpc.blob),
    re_path(r"^_actions/runtime/cache/(?P<token>[0-9a-f]{32})\Z", cache_rpc.archive),
    re_path(r"^_actions/runtime/(?P<rest>.*)\Z", actions_compat.runtime_unsupported),
    # The results clients resolve `/twirp/...` against ACTIONS_RESULTS_URL, so the path is absolute.
    re_path(rf"^twirp/{re.escape(artifact_rpc.SERVICE)}/(?P<method>[A-Za-z0-9_]{{1,64}})\Z", artifact_rpc.twirp),
    re_path(rf"^twirp/{re.escape(cache_rpc.SERVICE)}/(?P<method>[A-Za-z0-9_]{{1,64}})\Z", cache_rpc.twirp),
    re_path(
        r"^twirp/(?P<service>[A-Za-z0-9_.]{1,128})/(?P<method>[A-Za-z0-9_]{1,64})\Z",
        actions_twirp.unknown,
    ),
    path("assets/<path:asset>", http.web),
    re_path(r"^(?!(?:api|assets|git|_actions|twirp)(?:/|$)).*\Z", http.web),
]
