#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause
#
# Propagates pull requests merged into the QLI LTS kernel branch
# (qualcomm-linux/kernel qcom-6.18.y) onto resolute-qcom-devel.
#
# For each source PR it:
#   1. lists the PR's commits and drops those resolute-qcom-devel already
#      carries (matched by normalised subject or a "cherry picked from" line),
#      reverts of commits devel never had, and commit+revert pairs that cancel
#      out inside the set;
#   2. gathers dependent PRs:
#        explicit  - "Depends-on: #N" / ".../kernel/pull/N" in the PR body
#        stacked   - the PR's commits were merged through another PR
#        conflict  - an earlier qcom-6.18.y PR, absent from devel, touches a
#                    file the trial cherry-pick conflicts on
#        missing   - the set applies, but an added DT #include or DT Makefile
#                    .dtb/.dtbo reference names a file absent from the
#                    result; the qcom-6.18.y PR that added that file
#      and retries until the set applies cleanly or a limit is hit;
#   3. cherry-picks everything, in qcom-6.18.y merge order, onto one branch.
#      Every commit carries "(cherry picked from commit <sha>)" and a
#      "Propagated-from: <source PR URL>" trailer;
#   4. translates qcom config fragment changes into a
#      debian.qcom/config/annotations commit.
#
# --dry-run (default) does all of that in a throwaway worktree and writes a
# report. --apply pushes the branch and opens one PR into resolute-qcom-devel,
# or, when the set cannot be made to apply, opens a conflict issue instead.
#
# Requires git >= 2.32 and gh. GH_TOKEN must read the source repository;
# --apply also needs contents/pull-requests/issues write on this repository.

import argparse
import ast
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field

PREFIX_RE = re.compile(
    r"^\s*(?:(?:FROMLIST|FROMGIT|UPSTREAM|BACKPORT|PENDING|QCLINUX|FIXUP|WORKAROUND|"
    r"ANDROID|UBUNTU|SAUCE|NOUPSTREAM)\s*:\s*|\[[^\]]*\]\s*)+",
    re.IGNORECASE,
)
REVERT_RE = re.compile(r'^Revert "(.*)"\s*$')
REVERTS_SHA_RE = re.compile(r"This reverts commit ([0-9a-f]{40})")
PICKED_RE = re.compile(r"\(cherry picked from commit ([0-9a-f]{40})")
PR_SUBJECT_RE = re.compile(r"(?:\(#(\d+)\)\s*$|^Merge pull request #(\d+))")
CONFIG_SET_RE = re.compile(r"^\+(CONFIG_[A-Za-z0-9_]+)=(.+)$")
DT_INCLUDE_RE = re.compile(r'^\+\s*(?:#include|/include/)\s*([<"])([^>"]+)[>"]')
DTB_TOKEN_RE = re.compile(r"([A-Za-z0-9_.+-]+)\.dtbo?\b")
CONFIG_UNSET_RE = re.compile(r"^\+# (CONFIG_[A-Za-z0-9_]+) is not set$")
CONFIG_FRAGMENTS = ("arch/arm64/configs/*.config", "arch/arm64/configs/defconfig", "kernel/configs/*.config")
# Line-list files where both sides' additions are kept on conflict; the
# pre-merge build validates the result.
UNION_MERGE = ("arch/arm64/boot/dts/*/Makefile",)
ANNOTATIONS = "debian.qcom/config/annotations"
MARKER = "<!-- propagate-lts:{branch}#{pr} -->"
OPT_OUT_LABEL = "no-ubuntu-propagate"


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def run(cmd, cwd=None, check=True, env=None):
    res = subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed ({res.returncode}): {res.stderr.strip()}")
    return res


def git(*args, cwd=None, check=True):
    return run(["git", *args], cwd=cwd, check=check).stdout


def gh_api(path, paginate=False):
    cmd = ["gh", "api", "-H", "Accept: application/vnd.github+json", path]
    if paginate:
        out = run(cmd + ["--paginate", "--jq", ".[]"]).stdout
        return [json.loads(line) for line in out.splitlines() if line.strip()]
    return json.loads(run(cmd).stdout)


def is_fragment(path):
    return any(fnmatch.fnmatch(path, p) for p in CONFIG_FRAGMENTS)


def norm_subject(subject):
    return re.sub(r"\s+", " ", PREFIX_RE.sub("", subject)).strip().lower()


@dataclass
class Commit:
    sha: str
    subject: str
    body: str
    pr: int
    files: list = field(default_factory=list)
    # pick | config-only | present | noop-revert | cancelled | excluded | pending-skipped | empty
    status: str = "pick"
    note: str = ""


@dataclass
class SourcePR:
    number: int
    title: str
    url: str
    author: str
    body: str
    labels: list
    merge_sha: str
    order: int  # position of the merge on the source branch first-parent chain
    reason: str  # target | explicit | stacked | conflict | missing-file
    reason_detail: str = ""
    commits: list = field(default_factory=list)


class Propagator:
    def __init__(self, args):
        self.a = args
        self.src_ref = f"{args.source_remote}/{args.source_branch}"
        self.base = git("merge-base", self.src_ref, args.target_ref).strip()
        self.excludes = self._load_excludes()
        self._fp = None
        self._target_subjects = None
        self._target_picked = None
        self._owner_cache = {}
        self.prs = {}

    # ---------- indexes ----------

    def _load_excludes(self):
        path = self.a.exclude_file
        if not path or not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]

    @property
    def first_parent(self):
        """sha -> index on the source branch first-parent chain (oldest = 0)."""
        if self._fp is None:
            shas = git("rev-list", "--first-parent", "--reverse", f"{self.base}..{self.src_ref}").split()
            self._fp = {s: i for i, s in enumerate(shas)}
        return self._fp

    def _index_target(self):
        out = git("log", "--format=%H%x00%s", f"{self.base}..{self.a.target_ref}")
        self._target_subjects = {}
        for line in out.splitlines():
            sha, _, subj = line.partition("\0")
            self._target_subjects.setdefault(norm_subject(subj), sha)
        self._target_picked = {}
        out = git("log", "--format=%H%x00%B%x1e", "-E",
                  "--grep=cherry picked from commit|Propagated-from:",
                  f"{self.base}..{self.a.target_ref}")
        for rec in out.split("\x1e"):
            sha, _, body = rec.strip().partition("\0")
            for picked in PICKED_RE.findall(body):
                self._target_picked[picked] = sha

    def in_target(self, sha, subject):
        if self._target_subjects is None:
            self._index_target()
        if sha in self._target_picked:
            return self._target_picked[sha]
        return self._target_subjects.get(norm_subject(subject))

    # ---------- source PRs ----------

    def owner_merge(self, sha):
        """First-parent commit on the source branch that brought `sha` in."""
        if sha in self._owner_cache:
            return self._owner_cache[sha]
        if sha in self.first_parent:
            owner = sha
        else:
            desc = git("rev-list", "--first-parent", "--ancestry-path", f"{sha}..{self.src_ref}").split()
            owner = desc[-1] if desc else None
        self._owner_cache[sha] = owner
        return owner

    def pr_of_merge(self, merge_sha):
        subj = git("log", "-1", "--format=%s", merge_sha).strip()
        m = PR_SUBJECT_RE.search(subj)
        if m:
            return int(m.group(1) or m.group(2))
        pulls = gh_api(f"repos/{self.a.source_repo}/commits/{merge_sha}/pulls")
        for p in pulls:
            if p.get("merged_at") and p["base"]["ref"] == self.a.source_branch:
                return p["number"]
        return None

    def load_pr(self, number, reason, detail=""):
        if number in self.prs:
            return self.prs[number]
        data = gh_api(f"repos/{self.a.source_repo}/pulls/{number}")
        if not data.get("merged_at") or data["base"]["ref"] != self.a.source_branch:
            raise RuntimeError(f"PR #{number} is not merged into {self.a.source_branch}")
        merge_sha = data["merge_commit_sha"]
        api_shas = [c["sha"] for c in gh_api(f"repos/{self.a.source_repo}/pulls/{number}/commits", paginate=True)]
        reachable = [s for s in api_shas if run(["git", "merge-base", "--is-ancestor", s, self.src_ref],
                                               check=False).returncode == 0]
        if reachable:
            shas = reachable
        else:
            # Rebase/squash merge: the API SHAs never reached the branch.
            parents = git("log", "-1", "--format=%P", merge_sha).split()
            if len(parents) > 1:
                shas = git("rev-list", "--reverse", "--no-merges", f"{parents[0]}..{parents[1]}").split()
            else:
                shas = [merge_sha]
        owner = self.owner_merge(shas[-1]) or merge_sha
        pr = SourcePR(
            number=number, title=data["title"], url=data["html_url"], author=data["user"]["login"],
            body=data.get("body") or "", labels=[lb["name"] for lb in data.get("labels", [])],
            merge_sha=owner, order=self.first_parent.get(owner, 1 << 30), reason=reason, reason_detail=detail,
        )
        for sha in shas:
            if len(git("log", "-1", "--format=%P", sha).split()) > 1:
                continue  # merge commits inside the PR branch carry no patch of their own
            raw = git("log", "-1", "--format=%s%x00%B", sha)
            subj, _, body = raw.partition("\0")
            files = git("diff-tree", "--no-commit-id", "--name-only", "-r", sha).split()
            pr.commits.append(Commit(sha=sha, subject=subj.strip(), body=body, pr=number, files=files))
        self.prs[number] = pr
        log(f"  loaded #{number} ({reason}{': ' + detail if detail else ''}) - {len(pr.commits)} commit(s)")
        return pr

    def explicit_deps(self, pr):
        deps = set()
        repo_url = f"github.com/{self.a.source_repo}/pull/"
        for line in pr.body.splitlines():
            if not re.search(r"depend", line, re.IGNORECASE):
                continue
            deps.update(int(n) for n in re.findall(r"(?<![\w/])#(\d+)\b", line))
            deps.update(int(n) for n in re.findall(re.escape(repo_url) + r"(\d+)", line))
        deps.discard(pr.number)
        return sorted(deps)

    # ---------- classification ----------

    def classify(self):
        commits = [c for pr in self.ordered_prs() for c in pr.commits]
        by_sha = {c.sha: c for c in commits}
        for c in commits:
            if c.status == "empty":
                continue  # found already applied by a trial cherry-pick
            c.status, c.note = "pick", ""
            if self.excludes and c.files and all(any(fnmatch.fnmatch(f, p) for p in self.excludes) for f in c.files):
                c.status, c.note = "excluded", "only touches excluded paths"
                continue
            present = self.in_target(c.sha, c.subject)
            if present:
                c.status, c.note = "present", f"already on target as {present[:12]}"
                continue
            m = REVERT_RE.match(c.subject)
            if m:
                rsha = REVERTS_SHA_RE.search(c.body)
                rsha = rsha.group(1) if rsha else None
                if rsha in by_sha and by_sha[rsha].status == "pick":
                    by_sha[rsha].status, by_sha[rsha].note = "cancelled", f"reverted by {c.sha[:12]} in the same set"
                    c.status, c.note = "cancelled", f"reverts {rsha[:12]} in the same set"
                    continue
                if not self.in_target(rsha or "", m.group(1)):
                    c.status, c.note = "noop-revert", "reverted commit was never on target"
                    continue
            if self.a.skip_pending and c.subject.upper().startswith("PENDING:"):
                c.status, c.note = "pending-skipped", "PENDING commits are not propagated"
                continue
            if c.files and all(is_fragment(f) for f in c.files):
                # Ubuntu builds from annotations, not from the qcom config fragments.
                c.status, c.note = "config-only", f"translated into {ANNOTATIONS}"
        return commits

    def ordered_prs(self):
        return sorted(self.prs.values(), key=lambda p: (p.order, p.number))

    def plan(self):
        return [c for c in self.classify() if c.status == "pick"]

    # ---------- trial apply ----------

    def apply(self, workdir, commits):
        """Cherry-picks `commits` in order. Returns (failed_commit, conflict_files) or (None, [])."""
        attrs = os.path.join(os.path.dirname(workdir), "attributes")
        with open(attrs, "w", encoding="utf-8") as f:
            f.writelines(f"{p} merge=union\n" for p in UNION_MERGE)
        for c in commits:
            res = run(["git", "-c", f"core.attributesFile={attrs}", "cherry-pick", "-x", "--allow-empty", c.sha],
                      cwd=workdir, check=False)
            conflicted = git("diff", "--name-only", "--diff-filter=U", cwd=workdir).split() if res.returncode else []
            if conflicted and all(is_fragment(f) for f in conflicted):
                # Fragment hunks keep the target side; config-changes() carries them into annotations.
                run(["git", "checkout", "--ours", "--", *conflicted], cwd=workdir)
                run(["git", "add", "--", *conflicted], cwd=workdir)
                res = run(["git", "-c", "core.editor=true", "cherry-pick", "--continue"], cwd=workdir, check=False)
                c.note = f"kept target side of {', '.join(conflicted)}; config translated into {ANNOTATIONS}"
                conflicted = git("diff", "--name-only", "--diff-filter=U", cwd=workdir).split() if res.returncode else []
            if res.returncode != 0:
                if not conflicted and not git("status", "--porcelain", "--untracked-files=no", cwd=workdir).strip():
                    run(["git", "cherry-pick", "--skip"], cwd=workdir, check=False)
                    c.status, c.note = "empty", "content already on target"
                    continue
                run(["git", "cherry-pick", "--abort"], cwd=workdir, check=False)
                return c, [f for f in (conflicted or c.files) if not is_fragment(f)] or conflicted
            pr = self.prs[c.pr]
            run(["git", "commit", "--amend", "--no-edit", "--no-verify",
                 "--trailer", f"Propagated-from: {pr.url}"], cwd=workdir)
            if not git("diff", "--name-only", "HEAD~1", "HEAD", cwd=workdir).strip():
                run(["git", "reset", "--hard", "-q", "HEAD~1"], cwd=workdir)
                c.status, c.note = "empty", "content already on target"
        return None, []

    def conflict_candidates(self, failed, files):
        """Earlier source PRs, missing on target, that touch the conflicting files."""
        upto = self.prs[failed.pr].merge_sha
        parents = git("log", "-1", "--format=%P", upto).split()
        limit = parents[0] if parents else upto
        shas = git("log", "--format=%H%x00%s", "--no-merges", f"{self.base}..{limit}", "--", *files).splitlines()
        picked_shas = {c.sha for p in self.prs.values() for c in p.commits}
        found = {}
        for line in shas:
            sha, _, subj = line.partition("\0")
            if sha in picked_shas or self.in_target(sha, subj):
                continue
            owner = self.owner_merge(sha)
            num = self.pr_of_merge(owner) if owner else None
            if num and num not in self.prs:
                found.setdefault(num, []).append(sha[:12])
        return found

    def missing_refs(self, workdir, commits):
        """Files the applied DT changes reference that do not exist in the result tree."""
        def exists(path):
            return os.path.exists(os.path.join(workdir, path))

        missing = set()
        for c in commits:
            for path in c.files:
                d = os.path.dirname(path)
                if path.endswith((".dts", ".dtsi", ".dtso")) and exists(path):
                    for line in git("show", "--format=", "--unified=0", c.sha, "--", path).splitlines():
                        m = DT_INCLUDE_RE.match(line)
                        if not m:
                            continue
                        inc = m.group(2)
                        cands = ([os.path.normpath(os.path.join(d, inc))] if m.group(1) == '"' else []) + \
                                [f"include/{inc}", f"scripts/dtc/include-prefixes/{inc}"]
                        if not any(exists(x) for x in cands):
                            missing.add(cands[0])
                elif re.fullmatch(r"arch/arm64/boot/dts/[^/]+/Makefile", path) and exists(path):
                    with open(os.path.join(workdir, path), encoding="utf-8") as f:
                        composites = set(re.findall(r"^([A-Za-z0-9_.+-]+)-dtbs\s*:?=", f.read(), re.M))
                    src_composites = self.source_composites(path)
                    pending = [t for line in git("show", "--format=", "--unified=0", c.sha, "--", path).splitlines()
                               if line.startswith("+") and not line.startswith("+++")
                               for t in DTB_TOKEN_RE.findall(line)]
                    seen = set()
                    while pending:
                        base = pending.pop()
                        if base in seen or base in composites:
                            continue
                        seen.add(base)
                        srcs = [f"{d}/{base}.dts", f"{d}/{base}.dtso"]
                        if any(exists(x) for x in srcs):
                            continue
                        if base in src_composites:
                            # composite target defined only on the source branch: what is
                            # missing is whatever its components come from
                            pending += src_composites[base]
                        else:
                            missing.add(next((x for x in srcs if self.on_source(x)), srcs[0]))
        return sorted(missing)

    def source_composites(self, makefile):
        """{target: [component bases]} for `X-dtbs := a.dtb b.dtbo` lines in the source Makefile."""
        cache = self.__dict__.setdefault("_composites", {})
        if makefile not in cache:
            text = run(["git", "show", f"{self.src_ref}:{makefile}"], check=False).stdout
            cache[makefile] = {m.group(1): DTB_TOKEN_RE.findall(m.group(2)) for m in
                               re.finditer(r"^([A-Za-z0-9_.+-]+)-dtbs\s*:?=(.*)$", text, re.M)}
        return cache[makefile]

    def on_source(self, path):
        return run(["git", "cat-file", "-e", f"{self.src_ref}:{path}"], check=False).returncode == 0

    def adding_prs(self, paths):
        """Source PRs (not yet in the set) whose commits added `paths`."""
        found, unresolved = {}, []
        for path in paths:
            sha = git("log", "--format=%H", "--diff-filter=A", "--no-merges", "-1",
                      f"{self.base}..{self.src_ref}", "--", path).strip()
            owner = self.owner_merge(sha) if sha else None
            num = self.pr_of_merge(owner) if owner else None
            if num and num not in self.prs:
                found.setdefault(num, []).append(path)
            elif not num:
                unresolved.append(path)
        return found, unresolved

    def resolve(self, numbers):
        tmp = tempfile.mkdtemp(prefix="propagate-lts-")
        workdir = os.path.join(tmp, "wt")
        git("worktree", "add", "-q", "--detach", workdir, self.a.target_ref)
        self.workdir = workdir
        try:
            for n in numbers:
                self.load_pr(n, "target")
            queue = [(d, n) for n in numbers for d in self.explicit_deps(self.prs[n])]
            while queue:
                dep, parent = queue.pop(0)
                if dep not in self.prs:
                    pr = self.load_pr(dep, "explicit", f"#{parent} body declares the dependency")
                    queue += [(d, dep) for d in self.explicit_deps(pr)]
            for pr in list(self.prs.values()):
                owner_pr = self.pr_of_merge(pr.merge_sha)
                if owner_pr and owner_pr not in self.prs:
                    self.load_pr(owner_pr, "stacked", f"#{pr.number} was merged through it")
            failure = None
            for attempt in range(self.a.max_rounds + 1):
                run(["git", "reset", "--hard", "-q", self.a.target_ref], cwd=workdir)
                plan = self.plan()
                failed, files = self.apply(workdir, plan)
                if not failed:
                    missing = self.missing_refs(workdir, [c for c in plan if c.status == "pick"])
                    if not missing:
                        failure = None
                        break
                    log(f"  round {attempt}: applies, but references missing {', '.join(missing)}")
                    found, unresolved = self.adding_prs(missing)
                    failure = {"commit": "", "subject": "", "pr": numbers[0], "files": missing,
                               "candidates": {n: v for n, v in found.items()}, "kind": "missing-file"}
                    if unresolved or not found:
                        failure["why"] = (f"{', '.join(unresolved or missing)} not added by any "
                                          f"{self.a.source_branch} PR missing on target")
                        break
                    if len(self.prs) + len(found) > self.a.max_prs or attempt == self.a.max_rounds:
                        failure["why"] = "dependency limits reached while resolving missing files"
                        break
                    for num, paths in sorted(found.items()):
                        self.load_pr(num, "missing-file", f"adds {', '.join(paths)}")
                    continue
                log(f"  round {attempt}: {failed.sha[:12]} (#{failed.pr}) conflicts on {', '.join(files)}")
                failure = {"commit": failed.sha, "subject": failed.subject, "pr": failed.pr,
                           "files": files, "candidates": {}}
                cands = self.conflict_candidates(failed, files)
                failure["candidates"] = cands
                if not cands:
                    failure["why"] = "no earlier qcom-6.18.y PR missing on target touches the conflicting files"
                    break
                if len(self.prs) + len(cands) > self.a.max_prs:
                    failure["why"] = f"dependency set would exceed --max-prs={self.a.max_prs}"
                    break
                if attempt == self.a.max_rounds:
                    failure["why"] = f"still conflicting after --max-rounds={self.a.max_rounds}"
                    break
                for num, shas in sorted(cands.items()):
                    self.load_pr(num, "conflict", f"touches {', '.join(files)} via {', '.join(shas[:3])}")
            self.failure = failure
            if not failure:
                self.config_commit(workdir)
            self.final_head = git("rev-parse", "HEAD", cwd=workdir).strip()
        except BaseException:
            self.cleanup()
            raise

    def cleanup(self):
        if getattr(self, "workdir", None):
            git("worktree", "remove", "--force", self.workdir, check=False)
            shutil.rmtree(os.path.dirname(self.workdir), ignore_errors=True)
            self.workdir = None

    # ---------- config translation ----------

    def config_changes(self):
        changes = {}
        for c in self.plan_cache:
            frags = [f for f in c.files if is_fragment(f)]
            if not frags:
                continue
            diff = git("show", "--format=", "--unified=0", c.sha, "--", *frags)
            for line in diff.splitlines():
                m = CONFIG_SET_RE.match(line)
                if m:
                    changes[m.group(1)] = (m.group(2).strip(), c.pr)
                    continue
                m = CONFIG_UNSET_RE.match(line)
                if m:
                    changes[m.group(1)] = ("n", c.pr)
        return changes

    def config_commit(self, workdir):
        self.plan_cache = [c for c in self.classify() if c.status in ("pick", "config-only")]
        changes = self.config_changes()
        self.config = changes
        if not changes:
            return
        path = os.path.join(workdir, ANNOTATIONS)
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
        for name, (value, pr) in sorted(changes.items()):
            policy_re = re.compile(rf"^{re.escape(name)}\s+policy<(\{{.*\}})>\s*$")
            idx = next((i for i, ln in enumerate(lines) if policy_re.match(ln)), None)
            note = f"note<'propagated from {self.a.source_repo}#{pr} ({self.a.source_branch})'>"
            if idx is not None:
                policy = ast.literal_eval(policy_re.match(lines[idx]).group(1))
                policy["arm64"] = value
                lines[idx] = f"{name:<48}policy<{policy!r}>"
                continue
            block = [f"{name:<48}policy<{{'arm64': {value!r}}}>", f"{name:<48}{note}", ""]
            names = [(i, ln.split()[0]) for i, ln in enumerate(lines) if ln.startswith("CONFIG_") and " policy<" in ln]
            after = [i for i, n in names if n > name]
            pos = after[0] if after else len(lines)
            lines[pos:pos] = block
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines).rstrip("\n") + "\n")
        prs = sorted({pr for _, pr in changes.values()})
        msg = (f"UBUNTU: [Config] qcom: sync {', '.join(sorted(changes))} from {self.a.source_branch}\n\n"
               f"Translate the {self.a.source_branch} config fragment changes carried by this propagation\n"
               f"into {ANNOTATIONS}.\n\n" +
               "\n".join(f"Propagated-from: {self.prs[p].url}" for p in prs))
        git("add", ANNOTATIONS, cwd=workdir)
        bot = f"{os.environ['GIT_COMMITTER_NAME']} <{os.environ['GIT_COMMITTER_EMAIL']}>"
        git("commit", "-q", "--no-verify", f"--author={bot}", "-m", msg, cwd=workdir)

    # ---------- report ----------

    def report(self, targets):
        commits = self.classify() if self.failure else None
        if not self.failure:
            # keep statuses (empty) recorded during the successful apply
            commits = [c for pr in self.ordered_prs() for c in pr.commits]
        lead = self.prs[targets[0]]
        deps = [p for p in self.ordered_prs() if p.number not in targets]
        title = f"Propagate {self.a.source_branch} #{lead.number}: {lead.title}"
        if deps:
            title += f" (+{len(deps)} dependent PR{'s' if len(deps) > 1 else ''})"
        out = [f"Automated propagation from `{self.a.source_repo}` `{self.a.source_branch}` "
               f"onto `{self.a.target_branch}`.", "",
               "| Source PR | Why included | Author | Commits picked |", "|---|---|---|---|"]
        for p in self.ordered_prs():
            why = p.reason + (f" - {p.reason_detail}" if p.reason_detail else "")
            n = sum(1 for c in p.commits if c.status == "pick")
            out.append(f"| [#{p.number}]({p.url}) {p.title} | {why} | @{p.author} | {n}/{len(p.commits)} |")
        out += ["", "<details><summary>Commits</summary>", "", "| Status | Commit | Subject | Note |",
                "|---|---|---|---|"]
        for c in commits:
            out.append(f"| {c.status} | `{c.sha[:12]}` (#{c.pr}) | {c.subject} | {c.note} |")
        out += ["", "</details>", ""]
        cfg = getattr(self, "config", {}) or {}
        if cfg:
            out += [f"Config translated into `{ANNOTATIONS}`:", ""]
            out += [f"- `{k}={v}` (from #{pr})" for k, (v, pr) in sorted(cfg.items())] + [""]
        if self.failure:
            f = self.failure
            if f.get("kind") == "missing-file":
                out += ["### Missing files", "", f"The set applies on `{self.a.target_branch}` but references "
                        "files that do not exist there:", ""]
            else:
                out += ["### Conflict", "",
                        f"`{f['commit'][:12]}` {f['subject']} (#{f['pr']}) does not apply on "
                        f"`{self.a.target_branch}`; conflicting files:", ""]
            out += [f"- `{x}`" for x in f["files"]]
            out += ["", f"Reason automation stopped: {f.get('why', 'unknown')}.", ""]
            if f["candidates"]:
                out += ["Earlier missing qcom-6.18.y PRs touching those files:", ""]
                out += [f"- #{n}: {', '.join(s)}" for n, s in sorted(f["candidates"].items())] + [""]
        out += ["Every commit keeps `(cherry picked from commit <sha>)` and a `Propagated-from:` trailer "
                "naming its qcom-6.18.y PR.", ""]
        out += [MARKER.format(branch=self.a.source_branch, pr=p.number) for p in self.ordered_prs()]
        return title, "\n".join(out) + "\n"


def handled(args, number):
    """True if a PR or issue for this source PR already exists, or it already landed."""
    marker = MARKER.format(branch=args.source_branch, pr=number)
    url = f"github.com/{args.source_repo}/pull/{number}"
    if git("log", "-1", "--format=%H", "--fixed-strings", f"--grep=Propagated-from: https://{url}",
           f"{args.target_ref}").strip():
        return True
    for kind in ("pr", "issue"):
        out = run(["gh", kind, "list", "-R", args.repo, "--state", "all", "--limit", "5",
                   "--search", f'"propagate-lts:{args.source_branch}#{number}" in:body',
                   "--json", "body"], check=False).stdout or "[]"
        if any(marker in (item.get("body") or "") for item in json.loads(out)):
            return True
    return False


def discover(args):
    out = run(["gh", "pr", "list", "-R", args.source_repo, "--base", args.source_branch, "--state", "merged",
               "--limit", "100", "--search", f"merged:>={args.since}", "--json", "number,labels,mergedAt"]).stdout
    prs = sorted(json.loads(out), key=lambda p: p["mergedAt"])
    picked = []
    for p in prs:
        labels = {lb["name"] for lb in p["labels"]}
        if OPT_OUT_LABEL in labels:
            log(f"#{p['number']}: skipped ({OPT_OUT_LABEL})")
        elif handled(args, p["number"]):
            log(f"#{p['number']}: already handled")
        else:
            picked.append(p["number"])
    return picked


def emit(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pr", type=int, action="append", help="source PR number (repeatable); default: discover")
    ap.add_argument("--since", help="discover PRs merged on/after this date (YYYY-MM-DD)")
    ap.add_argument("--source-repo", default="qualcomm-linux/kernel")
    ap.add_argument("--source-branch", default="qcom-6.18.y")
    ap.add_argument("--source-remote", default="lts")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "qualcomm-linux/ubuntu-qcom-kernel"))
    ap.add_argument("--target-branch", default="resolute-qcom-devel")
    ap.add_argument("--target-ref", default=None, help="default: origin/<target-branch>")
    ap.add_argument("--exclude-file", default=os.path.join(os.path.dirname(__file__), "propagate-lts-exclude.txt"))
    ap.add_argument("--skip-pending", action="store_true", help="do not propagate PENDING: commits")
    ap.add_argument("--max-prs", type=int, default=10, help="cap on PRs folded into one propagation")
    ap.add_argument("--max-rounds", type=int, default=4, help="conflict-driven dependency rounds")
    ap.add_argument("--report-dir", default="propagate-lts-report")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    args.target_ref = args.target_ref or f"origin/{args.target_branch}"
    for k, v in (("NAME", "Ubuntu QCOM propagation bot"), ("EMAIL", "ubuntu-qcom-propagation@noreply.github.com")):
        os.environ.setdefault(f"GIT_COMMITTER_{k}", v)
    os.makedirs(args.report_dir, exist_ok=True)

    targets = args.pr or (discover(args) if args.since else [])
    if not targets:
        log("nothing to propagate")
        emit("result", "none")
        return 0

    results = []
    remaining = list(targets)
    while remaining:
        number = remaining.pop(0)
        log(f"== qcom-6.18.y #{number}")
        p = Propagator(args)
        try:
            p.resolve([number])
            folded = [n for n in p.prs if n != number and n in remaining]
            for n in folded:
                remaining.remove(n)  # already part of this propagation
            title, body = p.report([number])
            result = "conflict" if p.failure else ("noop" if p.final_head == git("rev-parse", args.target_ref).strip()
                                                   else "pr")
            branch = f"propagate/{args.source_branch}/pr-{number}"
            with open(os.path.join(args.report_dir, f"pr-{number}.md"), "w", encoding="utf-8") as f:
                f.write(f"# {title}\n\nResult: **{result}**  branch: `{branch}`  head: `{p.final_head[:12]}`\n\n{body}")
            entry = {"pr": number, "result": result, "branch": branch, "head": p.final_head,
                     "included": [x.number for x in p.ordered_prs()], "title": title}
            if args.apply and result == "pr":
                git("push", "-f", "origin", f"{p.final_head}:refs/heads/{branch}")
                url = run(["gh", "pr", "create", "-R", args.repo, "--base", args.target_branch, "--head", branch,
                           "--title", title, "--body", body, "--label", "auto-propagated"]).stdout.strip()
                entry["url"] = url
            elif args.apply and result == "conflict":
                lead = p.prs[number]
                url = run(["gh", "issue", "create", "-R", args.repo, "--title",
                           f"Propagation conflict: {args.source_branch} #{number}: {lead.title}",
                           "--body", f"@{lead.author} please port this onto `{args.target_branch}` manually.\n\n{body}",
                           "--label", "propagation-conflict", "--assignee", lead.author]).stdout.strip()
                entry["url"] = url
            results.append(entry)
            log(f"   -> {result} {entry.get('url', '')}")
        finally:
            p.cleanup()
    with open(os.path.join(args.report_dir, "results.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    emit("result", ",".join(sorted({r["result"] for r in results})))
    emit("prs", ",".join(r["url"] for r in results if r.get("url") and r["result"] == "pr"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
