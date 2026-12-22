"""Two offline failures at the same endpoint. Count POSTs and accepted writes separately."""
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

if __package__:
    from .delivery_lab import Lab
else:
    from delivery_lab import Lab


@contextmanager
def refuse_once(plant, *, body=None, code=429):
    """Match the challenge Controller's pre-handler rejection on the first POST."""
    original = plant.request
    posts = []
    if body is None:
        body = {"error": "Rate limit exceeded", "retry_after_seconds": 60}

    def request(method, url, **kwargs):
        if method == "POST":
            posts.append(url)
            if len(posts) == 1:
                return plant.response(body, code)
        return original(method, url, **kwargs)

    with patch.object(plant, "request", side_effect=request):
        yield posts


def exercise(failure):
    with Lab().open() as lab:
        if failure not in ("limited", "lost"):
            raise ValueError(failure)
        rows = []
        lab.plant.timeout_write = failure == "lost"
        # In the lost-reply case the fake accepts writes before raising Timeout.
        failure_context = refuse_once(lab.plant) if failure == "limited" else nullcontext()
        with failure_context as attempts:
            for second in (0, 1, 59, 60, 61):
                if second:
                    lab.plant.timeout_write = False
                    if second == 61 and lab.plant.writes:
                        lab.plant.actuators["details"][lab.name]["effective"] = 1
                    lab.advance(second - rows[-1]["second"])
                result = lab.propose()
                state = lab.runtime.response_snapshot()
                accepted = len(lab.plant.writes)
                rows.append(dict(second=second, status=result["status"],
                                 detail=result.get("reason") or result.get("feedback"),
                                 posts=len(attempts) if attempts is not None else accepted,
                                 accepted=accepted, attention=state["requires_attention"]))
        return rows


def main():
    for case in ("limited", "lost"):
        print(f"\n{case}  |  new proposal at each row, simulated time")
        print("  s  result              reason or feedback               POST  accepted  attention")
        for row in exercise(case):
            print("{second:>3}  {status:<19} {detail:<32} {posts:>4}  {accepted:>8}  {attention!s:>9}".format(**row))


if __name__ == "__main__":
    main()
