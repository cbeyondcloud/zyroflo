# CI hosts: every vendor fact the ledger check's templates rely on (T730)

Read on 2026-12-17 from each vendor's public documentation, as cited per row. Nothing here was read from a
running GitLab, Bitbucket or Azure DevOps, and no template under `sdlc_templates/{gitlab,bitbucket,azure}/` has
been run on one: **each is "not yet run against a live host"**. A fact a template needs that is not in this
file is not used. Rows marked *(reused)* were read on 2026-12-16/17 for the same hosts' CI files in the
Zyroflo Agents product and are cited from the same pages.

The deciding facts of the installer itself (which `origin` hosts are known by name) are not vendor
behaviour: they are the hosts' public names (github.com, gitlab.com, bitbucket.org, dev.azure.com and
`<org>.visualstudio.com`), and a server of any other name is never guessed.

## GitLab (`https://docs.gitlab.com/<page>/`)

| Fact | Documented | Page |
|---|---|---|
| Which file runs | `.gitlab-ci.yml` in the root, unless the project setting "CI/CD configuration file" names another *(reused)* | `ci/pipelines/settings` |
| `include: local` | a file "in the same repository and branch as the configuration file"; a full path from the root, ending `.yml` or `.yaml` *(reused)* | `ci/yaml` |
| Merge request pipelines | only if a job or `workflow` has a rule for them; "Rules defined in `include:` [...] do not satisfy this requirement. You must define matching `rules:` or `workflow: rules` directly in `.gitlab-ci.yml`." *(reused)* | `ci/pipelines/merge_request_pipelines` |
| A branch edits its own check | a merge request pipeline runs the source branch's configuration *(reused)* | `ci/pipelines/merge_request_pipelines` |
| A fork's merge request | its pipeline runs in the fork, with the fork's configuration and variables *(reused)* | `ci/pipelines/merge_request_pipelines` |
| `CI_PIPELINE_SOURCE` | `merge_request_event`, `push`, `schedule`, `web`, `api`, `trigger`, ... *(reused)* | `ci/jobs/job_rules` |
| `CI_MERGE_REQUEST_SOURCE_BRANCH_NAME` | "The source branch name of the merge request." | `ci/variables/predefined_variables` |
| `CI_MERGE_REQUEST_TARGET_BRANCH_NAME` | "The target branch name of the merge request." | `ci/variables/predefined_variables` |
| `CI_COMMIT_SHA` | the source branch's head in a merge request pipeline, the temporary merge commit in a merged results pipeline *(reused)* | `ci/variables/predefined_variables`, `ci/pipelines/merged_results_pipelines` |
| `CI_COMMIT_REF_NAME` | "The branch or tag name for which project is built." | `ci/variables/predefined_variables` |
| `CI_SERVER_URL` | "The base URL of the GitLab instance, including protocol and port." | `ci/variables/predefined_variables` |
| `CI_PROJECT_PATH` | "The project namespace with the project name included." | `ci/variables/predefined_variables` |
| `GIT_STRATEGY: clone`, `GIT_DEPTH: "0"` | a job variable; the project's own setting wins, so the job fetches what is missing *(reused: the same job shape)* | `ci/runners/configure_runners` |
| `image: name@sha256:...` | an image by digest *(reused)* | `ci/yaml` |
| `inherit: default: false`, `variables: false` | a job takes nothing from `default:` and global `variables:` *(reused)* | `ci/yaml` |
| `resource_group: <name>` | "Use resource groups to strategically control the concurrency of the jobs"; "To ensure that a `deploy` job runs once at a time, you can specify" `resource_group: production` | `ci/resource_groups` |
| `CI_PIPELINE_SOURCE` `web` | a pipeline a person starts with "Run pipeline" *(reused: the values list)* | `ci/jobs/job_rules` |
| Pipeline schedules | "In the left sidebar, select **Build** > **Pipeline schedules**", "Select **New schedule**"; a schedule's variables "are available only when the scheduled pipeline runs"; "Select the branch or tag for the pipeline"; no keyword in the file makes one | `ci/pipelines/schedules` |
| A schedule that stops | "If a scheduled pipeline status changes to `Inactive` unexpectedly, the schedule owner might have been blocked or removed from the project." | `ci/pipelines/schedules` |
| "Pipelines must succeed" | one project setting; also blocks a merge request with no pipeline *(reused)* | `user/project/merge_requests/auto_merge` |
| `[skip ci]` | the pipeline is skipped; with "Skipped pipelines are considered successful" on, that passes "Pipelines must succeed" *(reused)* | `ci/pipelines` |
| Enforcing a job | code owner approval (Premium) protects files; a pipeline execution policy (Ultimate) adds jobs a branch cannot edit *(reused)* | `user/project/codeowners`, `user/application_security/policies/pipeline_execution_policies` |
| A project access token over HTTPS | "Any non-blank value as a username", "The project access token as the password" | `user/project/settings/project_access_tokens` |
| `timeout` (a job) | "Define a custom job-level timeout that takes precedence over the project-wide setting"; a period "written in natural language" (`3 hours 30 minutes`, `60 minutes`). Read 2026-12-17 (Z4 review M8); the Zyroflo Agents ledger job uses `timeout: 10 minutes` | `ci/yaml` |
| The job's own checkout, for a later `git fetch origin` | Not stated. `ci/jobs/ci_job_token`: "Use `gitlab-ci-token` as the user, and the value of the job token as the password" (for a clone a person writes). `runner/configuration/feature-flags`, `FF_GIT_URLS_WITHOUT_TOKENS` (default `false`): "When enabled, GitLab Runner doesn't embed the job token anywhere during Git configuration or command execution. Instead, it sets up a Git credential helper". Read 2026-12-17 (Z4 review S2): the runner configures git with the job token either way, but no page says `origin` stays usable for the job's own fetch - the script's two fetches rest on it, and a failed one stops the check red (exit 2), never green | `ci/jobs/ci_job_token`, `runner/configuration/feature-flags` |
| `write_repository` | "Grants read and write access (pull and push) to repositories ... or the repository in the project for a project access token. Uses Git-over-HTTP." | `security/tokens/access_token_scopes` |

## Bitbucket Cloud (`https://support.atlassian.com/bitbucket-cloud/docs/<page>/`)

| Fact | Documented | Page |
|---|---|---|
| Which file | `bitbucket-pipelines.yml` in the root, as the branch has it, so a branch can edit the check it must pass *(reused)* | `configure-bitbucket-pipelinesyml` |
| Another file's steps | `import:` needs the Premium plan *(reused)*: so the step stands in the one file and runs a script | `share-pipelines-configurations` |
| `pull-requests:` | maps a glob of the **source** branch to steps; only the first matching one runs; `**` is every branch *(reused)* | `pipeline-start-conditions` |
| What runs | the destination is merged into the source first *(reused)* | `pipeline-start-conditions` |
| Forks | "Pull requests from a forked repository don't trigger the pipeline." *(reused)* | `pipeline-start-conditions` |
| `BITBUCKET_BRANCH`, `BITBUCKET_PR_DESTINATION_BRANCH` | as named; the `PR` one only in pull request pipelines *(reused)* | `variables-and-secrets` |
| Clone depth | 50 commits unless `clone: depth: full` *(reused)* | `git-clone-behavior` |
| A step's `image:` | "The name of the Docker image which may or may not include registry URL, tag, and digest value." *(reused; schema `image_name` of Atlassian's published `bitbucket-pipelines.schema.json`)* | schema |
| `[skip ci]` | no pipeline *(reused)* | `pipeline-triggers` |
| Enforcing a check | "Minimum number of successful builds for the last commit with no failed builds and no in progress builds"; on Free and Standard a merge check only warns; "Prevent a merge with unresolved merge checks" is Premium *(reused)* | `suggest-or-require-checks-before-a-merge` |
| `CODEOWNERS` | adds reviewers; requires nobody *(reused)* | `set-up-and-use-code-owners` |

Not documented to us, so not used: a multi-line command in one `script` item (each item is one command,
`sh .bitbucket/sdlc-ledger.sh`), `max-time` (so the step has no timeout of its own). Scheduled jobs
(`custom:` pipelines) are not shipped.

Whether a later `git fetch` in a step is authenticated: not documented. `git-clone-behavior` (read
2026-12-17, Z4 review S2) describes `clone: depth` ("Use `full` for a full clone") and nothing about a fetch
after the clone. The step clones with `depth: full`, so the script's `--unshallow` is not needed there; its
fetch of the destination branch rests on the clone's `origin` credential, and a failed fetch stops the
check red (exit 2), never green. Not yet run against a live host.

## Bitbucket Data Center

No CI of its own: the installer writes no CI file and prints the command for a Jenkins or Bamboo job.

## Azure DevOps (`https://learn.microsoft.com/en-us/azure/devops/<page>?view=azure-devops`)

| Fact | Documented | Page |
|---|---|---|
| Pull request builds | "In Azure Repos Git, this functionality is implemented using branch policies"; "you cannot configure a PR trigger in the YAML file" *(reused)* | `pipelines/repos/azure-repos-git` |
| Build validation | a policy on the target branch, "Automatic (whenever the source branch is updated)", "Required"; needs Project Administrators or Edit policies; `az repos policy build create --blocking true --branch main --build-definition-id <id> --repository-id <id> --enabled true --manual-queue-only false --queue-on-source-update-only true --valid-duration 0 --display-name ...` *(reused)* | `repos/git/branch-policies` |
| What a pull request build checks out | "The Build.SourceVersion commit for a PR build is the merge commit (not the commit on the source branch)" *(reused)* | `pipelines/build/variables` |
| `System.PullRequest.SourceBranch`, `.TargetBranch` | `refs/heads/...`; the target "initialized only if the build ran because of a Git PR affected by a branch policy" *(reused)* | `pipelines/build/variables` |
| `Build.Reason` | `PullRequest`, `Schedule`, `Manual`, ... *(reused)* | `pipelines/build/variables` |
| As environment variables | "variable names become uppercase, and periods turn into underscores" (`SYSTEM_PULLREQUEST_SOURCEBRANCH`) *(reused)* | `pipelines/process/variables` |
| `trigger: none` | "Disable CI triggers." *(reused)* | `pipelines/yaml-schema/trigger` |
| `pool: vmImage:` | valid only in the Microsoft-hosted pool *(reused)* | `pipelines/yaml-schema/pool` |
| `condition: eq(variables['Build.Reason'], 'PullRequest')` | the conditions page's own example *(reused)* | `pipelines/process/conditions` |
| A container job | `container: <image>` on a job runs its steps in that image *(reused)*. Its Linux image needs, verbatim (read 2026-12-17, Z4 review S3): "Bash installed."; "GNU C Library (`glibc`)-based."; "No `ENTRYPOINT`."; "`USER` provided with access to `groupadd` and other privileged commands without using `sudo`."; "Ability to run Node.js, which the agent provides." The pinned image is glibc (Debian trixie) with no `ENTRYPOINT` (its manifest, below); its user, `bash` and running the agent's Node.js are not checked here - not yet run against a live host | `pipelines/process/container-phases` |
| `timeoutInMinutes` (a job) | "Time to wait for this job to complete before the server kills it"; "The default `timeoutInMinutes` is set to 60 minutes." Read 2026-12-17 (Z4 review M8) | `pipelines/yaml-schema/jobs-job` |
| `checkout: self` with `fetchDepth: 0` | fetches everything; new pipelines fetch depth 1 by default *(reused)* | `pipelines/yaml-schema/steps-checkout` |
| `persistCredentials: true` | the checkout keeps the job's token for later git commands *(reused)* | `pipelines/yaml-schema/steps-checkout` |
| Who approves changes to a path | a required "Automatically included reviewers" policy on a path *(reused)* | `repos/git/branch-policies` |
| A branch edits its own check | "the YAML file resulting from merging the source and target branches of the PR is evaluated" *(reused)* | `pipelines/repos/azure-repos-git` |

Scheduled jobs are not shipped for Azure.

## The image

All three hosts run `ghcr.io/astral-sh/uv:0.12.1-python3.12-trixie@sha256:f99e4b4328b336749b2371a6b998bfaec35d058f314f906a0d3100313c397a48`,
the image Zyroflo Agents' GitLab, Bitbucket and Azure templates pin by the same digest. Its configuration was
read from its registry manifest for linux/amd64 on 2026-12-17 (not run) *(reused)*: no `Entrypoint`, Debian
trixie, Python 3.12, git, uv. GitHub's template pins its actions by commit sha; these pin the image by digest.

## git

A `.gitattributes` in a folder applies to the paths under it and wins over one nearer the root; `text eol=lf`
checks a file out with LF whatever `core.autocrlf` says (`https://git-scm.com/docs/gitattributes`). Each
host's scripts get one (`*.sh text eol=lf`, Z4 review S1).

`git merge-base`, `git fetch --unshallow`, `git rev-parse --is-shallow-repository` and a `credential.helper`
that prints `username=` and `password=` lines (`https://git-scm.com/docs/gitcredentials`,
`https://git-scm.com/docs/git-credential`) are git's own, the same on every host.
