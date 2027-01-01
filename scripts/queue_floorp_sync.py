"""Wait for Floorp's PR checks, enqueue the pinned revision and verify its merge."""

import json
import os
import subprocess
import sys
import time

PR_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      id state baseRefName baseRefOid headRefName headRefOid isCrossRepository
      mergeStateStatus
      mergeQueueEntry { position state }
      commits(last: 1) { nodes { commit { oid statusCheckRollup { state } } } }
    }
  }
}
"""

OPEN_SYNCS = """
query($owner: String!, $repo: String!, $branch: String!) {
  repository(owner: $owner, name: $repo) {
    pullRequests(first: 1, states: [OPEN], baseRefName: "main", headRefName: $branch) {
      nodes { number mergeQueueEntry { state } }
    }
  }
}
"""

ENQUEUE = """
mutation($id: ID!, $head: GitObjectID!) {
  enqueuePullRequest(input: {pullRequestId: $id, expectedHeadOid: $head}) {
    mergeQueueEntry { position state }
  }
}
"""


def graphql(query, **variables):
    result = subprocess.run(
        ["gh", "api", "graphql", "--input", "-"],
        input=json.dumps({"query": query, "variables": variables}),
        text=True, stdout=subprocess.PIPE, check=True, timeout=60,
    )
    response = json.loads(result.stdout)
    if response.get("errors"):
        raise RuntimeError(response["errors"])
    return response["data"]


def check_before_push(repository, branch):
    # A previous run may have timed out while GitHub was still testing the group.
    owner, repo = repository.split("/")
    data = graphql(OPEN_SYNCS, owner=owner, repo=repo, branch=branch)
    for pr in data["repository"]["pullRequests"]["nodes"]:
        if pr["mergeQueueEntry"]:
            raise RuntimeError(f"Refusing to overwrite queued sync PR #{pr['number']}")


def wait_for_merge(repository, number, branch, base, head):
    owner, repo = repository.split("/")
    queued = False
    deadline = time.monotonic() + 340 * 60  # Leave time for checkout and push.
    failures = 0
    while time.monotonic() < deadline:
        try:
            data = graphql(PR_QUERY, owner=owner, repo=repo, number=number)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            # Retry reads only. An enqueue request may already have succeeded.
            failures += 1
            if failures >= 3:
                raise
            time.sleep(60)
            continue
        failures = 0
        pr = data["repository"]["pullRequest"]
        if (pr["headRefOid"] != head or pr["headRefName"] != branch
                or pr["isCrossRepository"] or pr["baseRefName"] != "main"):
            raise RuntimeError("Unexpected sync PR branch or head revision")
        if pr["state"] == "MERGED":
            print(f"{repository}#{number} merged at head {head}")
            return
        if pr["state"] != "OPEN":
            raise RuntimeError("Sync PR closed without merging")

        entry = pr["mergeQueueEntry"]
        if entry:
            # The queue tests its own merge group against the latest base.
            queued = True
            print(f"Merge queue: {entry}")
        elif queued:
            raise RuntimeError("Sync PR left the merge queue without merging")
        else:
            if pr["baseRefOid"] != base:
                raise RuntimeError("Floorp main changed before queue admission")
            commit = pr["commits"]["nodes"][0]["commit"]
            if commit["oid"] != head:
                raise RuntimeError("Check results are for a different revision")
            checks = (commit["statusCheckRollup"] or {}).get("state")
            status = pr["mergeStateStatus"]
            print(f"PR #{number}: checks={checks}, mergeStateStatus={status}")
            if checks in ("FAILURE", "ERROR") or status in ("DIRTY", "DRAFT"):
                raise RuntimeError("Floorp checks failed or PR cannot merge")
            # The rollup can be green before a required job is even created.
            # CLEAN also requires GitHub's branch protection rules to be met.
            if checks == "SUCCESS" and status == "CLEAN":
                result = graphql(ENQUEUE, id=pr["id"], head=head)
                entry = result["enqueuePullRequest"]["mergeQueueEntry"]
                if not entry:
                    raise RuntimeError("GitHub did not confirm queue admission")
                print(f"Enqueued {head}: {entry}")
                queued = True
        time.sleep(60)
    raise TimeoutError(f"Timed out waiting for {repository}#{number} (queued={queued})")


if __name__ == "__main__":
    repository = os.environ["FLOORP_REPOSITORY"]
    branch = os.environ["SYNC_BRANCH"]
    if sys.argv[1:] == ["--before-push"]:
        check_before_push(repository, branch)
    else:
        wait_for_merge(
            repository, int(os.environ["PR_NUMBER"]), branch,
            os.environ["EXPECTED_BASE_SHA"], os.environ["EXPECTED_HEAD_SHA"],
        )
