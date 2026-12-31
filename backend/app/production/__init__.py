"""Production handlers are explicitly registered. Only registered stages may be claimed."""

from app.harness.context import Handler


def handlers() -> dict[str, Handler]:
    from app.production.assets import assets
    from app.production.decisions import evaluate, judge
    from app.production.development import develop
    from app.production.packaging import package, verify
    from app.production.planning import plan
    from app.production.testing import test_preview

    return {
        "evaluate": evaluate,
        "judge": judge,
        "plan": plan,
        "assets": assets,
        "develop": develop,
        "test": test_preview,
        "package": package,
        "verify": verify,
    }
