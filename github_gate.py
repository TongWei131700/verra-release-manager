"""GitHub identity and approval checks for production releases."""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

LOGIN = re.compile(r"[A-Za-z0-9-]{1,100}(?:\[bot\])?")
SHA = re.compile(r"[0-9a-f]{40}")


def api(path, token=None):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "verra-release-manager"}
    bearer = token if token is not None else os.environ.get("VERRA_GITHUB_TOKEN")
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    with urllib.request.urlopen(urllib.request.Request("https://api.github.com" + path, headers=headers), timeout=15) as response:
        return json.load(response)


def repo_path(project):
    return "/repos/" + project["repository"]


def actor(project, token):
    if not token:
        return {"login": None, "admin": False}
    user = api("/user", token)
    repo = api(repo_path(project), token)
    return {"login": user["login"], "admin": repo.get("permissions", {}).get("admin") is True}


def require_admin(project, token):
    identity = actor(project, token)
    if not identity["admin"]:
        raise ValueError("只有业务仓库的 GitHub 管理员可以执行发布操作")
    return identity["login"]


def pages(path, token=None):
    separator = "&" if "?" in path else "?"
    for page in range(1, 11):
        values = api(path + separator + f"per_page=100&page={page}", token)
        yield from values
        if len(values) < 100:
            return
    raise ValueError("GitHub 返回的列表超过安全检查上限")


def selectable_branches(project, token=None):
    base = repo_path(project)
    ref = urllib.parse.quote(project["ref"], safe="")
    pulls = list(pages(base + "/pulls?state=all&sort=updated&direction=desc&base=" + ref, token))
    relevant = [pr for pr in pulls if
                (pr.get("head", {}).get("repo") or {}).get("full_name", "").lower() == project["repository"].lower()
                and (pr.get("state") == "open" or pr.get("merged_at"))]
    current = {branch["name"]: branch["commit"]["sha"] for branch in pages(base + "/branches", token)}
    by_branch = {}
    for pr in relevant:
        branch = pr["head"]["ref"]
        if branch not in current or current[branch] == pr["head"]["sha"]:
            by_branch.setdefault(branch, pr["number"])
    # Deleted source branches remain selectable through their merged pull requests.
    for branch in current:
        by_branch.setdefault(branch, None)
    return [{"name": name, "pr": number} for name, number in by_branch.items()]


def review_status(project, number, token=None):
    base = repo_path(project)
    pr = api(f"{base}/pulls/{number}", token)
    head_repo = (pr.get("head", {}).get("repo") or {}).get("full_name", "")
    if head_repo.lower() != project["repository"].lower() or pr["base"]["ref"] != project["ref"]:
        raise ValueError("请选择本仓库中提交到发布分支的 PR")
    head = pr["head"]["sha"]
    author = pr["user"]["login"].lower()
    latest = {}
    for review in pages(f"{base}/pulls/{number}/reviews", token):
        user = (review.get("user") or {}).get("login", "")
        if user and review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            latest[user.lower()] = review

    reviewers = []
    for review in latest.values():
        login = review["user"]["login"]
        if login.lower() == author or not LOGIN.fullmatch(login):
            continue
        if review["state"] != "APPROVED" or review.get("commit_id") != head:
            continue
        if review.get("author_association") == "OWNER":
            reviewers.append(login)
        elif token:
            try:
                permission = api(f"{base}/collaborators/{urllib.parse.quote(login, safe='')}/permission", token)
                if permission.get("permission") in {"admin", "maintain", "write"}:
                    reviewers.append(login)
            except urllib.error.HTTPError as error:
                if error.code not in (403, 404):
                    raise
    blocked = any(review["state"] == "CHANGES_REQUESTED" and
                  review.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"}
                  for review in latest.values())
    return {"number": number, "branch": pr["head"]["ref"], "title": pr["title"], "url": pr["html_url"],
            "files": pr["changed_files"], "additions": pr["additions"], "deletions": pr["deletions"],
            "head": head, "merged": pr["merged"], "merge_sha": pr["merge_commit_sha"],
            "reviewers": reviewers, "approved": bool(reviewers) and not blocked, "blocked": blocked}


def require_review(project, number, token, candidate=None):
    review = review_status(project, number, token)
    if not review["approved"]:
        raise ValueError("需要有写入权限的业务仓库审阅者审批当前提交，且未解决的变更请求必须先处理")
    if not review["merged"] or not SHA.fullmatch(review["merge_sha"] or ""):
        raise ValueError("审批通过后，请先把该 PR 合入发布分支")
    if candidate and (candidate["sha"] != review["merge_sha"] or candidate["reviewHead"] != review["head"]):
        raise ValueError("候选版本与已审批的提交不一致")
    return review
