# AGENTS.md

## Purpose
Instructions for coding agents working in this repository. Keep changes focused, safe, and easy to review.

## Project Context
- Stack: Django app (`authorizations`) with templates and static assets.
- Public-facing auth workflows exist (login, account recovery, fighter page actions).
- Roles/permissions are central to behavior (marshal, regional, kingdom officer roles).

## Read-Only Code Access

- The owner grants standing permission to read this project's tracked source code, tests, templates, documentation, configuration templates, and Git history as needed for project work. This covers the local checkout, the project's GitHub repository, and the deployed An Tir checkout.
- Use read-only Git or file inspection through the configured SSH identity when reading deployed code. Obtain separate authorization to access credentials, live configuration, application data, logs, service permissions, or backup status. Follow Release Hygiene for hosted changes and releases.

## High-Impact Rules
- Preserve permission boundaries. Do not loosen auth checks unless explicitly requested.
- Avoid account/email enumeration in recovery flows unless explicitly approved by the owner.
- Keep rate limiting/throttling in place for account recovery and login-instruction flows.
- Prefer server-side enforcement for any action that appears conditionally in UI.
- Treat selected people/accounts as ID-first internally. Names, branches, member numbers, and emails are search/display aids; once a person is selected, carry and use `Person.user_id`/`User.id` for all writes and follow-up lookups.
- When changing workflows that touch people, authorizations, documents, notes, waivers, offices, sanctions, or history, confirm the behavior accounts for tombstoned merged accounts and survivor-account redirects.

## Where Things Live
- Main app logic: `authorizations/views.py`, `authorizations/permissions.py`, `authorizations/models.py`
- Templates: `authorizations/templates/authorizations/`
- Tests: `authorizations/tests/`
- Changelog: `CHANGELOG.md`
- Deployment workflow: `deployment_workflow.md`

## Editing Guidelines
- Make minimal, surgical changes that solve the requested issue.
- Match existing coding and template style.
- Do not refactor unrelated code in the same change.
- Do not remove existing logging/messages unless necessary for the requested change.
- Keep user-facing text clear and non-ambiguous.

## Testing Expectations
- Add/update targeted tests when behavior changes.
- For person/account workflows, include duplicate-name and merged-account coverage when IDs, history, documents, or authorization ownership are affected.
- Prefer focused test execution first, then broader tests when feasible.
- If local DB/services are unavailable, report what was attempted and what blocked validation.

## Common Commands
- Run app: `venv\Scripts\python.exe manage.py runserver`
- Run all tests: `venv\Scripts\python.exe manage.py test`
- Run one test: `venv\Scripts\python.exe manage.py test authorizations.tests.test_views.SomeTestClass.test_name`

## Release Hygiene
- Follow the deployment and branch policy in `deployment_workflow.md`.
- Create a dedicated branch before editing, including for small fixes and documentation changes. Use `agent/<work-item-slug>` for agent work. Start from current, verified `main` unless the owner approves a different base, and report the base commit and final commit (or uncommitted state) at handoff. Do not develop or push directly on `main`.
- Keep each branch focused. Preserve unfinished or unrelated work; use a separate worktree when another branch needs attention. Never switch a dirty checkout or move its changes to make room for a hotfix.
- Local commits are allowed when review-ready. Pushing a branch, deploying staging, merging a pull request, and deploying production are separate actions requiring owner authorization for their respective scope. This workflow is not standing permission to publish, merge, or deploy.
- Required release sequence: local validation on the branch; authorized branch push and pull request; branch staging test and owner merge approval; merge to `main`; final staging test of the exact merged release commit; new explicit production approval; deploy that exact commit; verify production; tag the verified release. Include version/changelog changes before final staging validation.
- A hotfix uses its own branch/worktree and the same staging and approval gates. After it lands, promptly merge updated `main` into unfinished feature branches, review conflicts, and retest; do not carry unfinished feature code into the emergency release.
- Shared staging has one identified branch/commit under test at a time. Coordinate before replacing it, and repeat acceptance testing if its deployed commit changes.
- Undo a published merge with a reviewed revert, not a history rewrite or force-push. Code reverts do not undo database migrations or data changes; plan and approve those separately.
- Treat staging and production as separate deployment phases. After staging, stop and wait for a new, explicit production approval from the owner; never infer that approval from a target launch date or from successful automated checks.
- Deploy only the exact commit the owner approved on staging. Any intervening change must return to staging and pass the approval gate again.
- After exact-commit production approval, use configured deployment credentials and the narrowly scoped service restart in `deployment_workflow.md`. Verify the live release before pushing its authorized tag. Provisioning or broadening production access requires separate owner approval.
- For user-visible behavior changes, add an entry to the `## [UNRELEASED]` section of `CHANGELOG.md`. Entry should be added as if it is talking to an end user, not a developer. For instance, it should not reference any internal implementation details.
- For security-sensitive changes (auth, recovery, permissions), include tests in the same change.
- Every new, renamed, or behaviorally changed Django management command must be documented in `authorizations/management/commands/README.md` in the same change. Include its safety mode, safest command first, and the explicit flag required to write data.

## Avoid
- Destructive git operations (`reset --hard`, force-checkouts) unless explicitly requested.
- Silent behavior changes in authentication/recovery flows.
- Introducing new dependencies unless clearly justified.
