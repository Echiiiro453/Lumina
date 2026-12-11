import sys

import pytest


def pytest_addoption(parser):
    parser.addoption("--run-live", action="store_true", help="Run tests that use YouTube and real downloads.")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--run-live"):
        skip_live = pytest.mark.skip(reason="Requires --run-live")
        for item in items:
            if "live" in item.keywords:
                item.add_marker(skip_live)


@pytest.fixture(scope="session")
def isolated_data(tmp_path_factory, request):
    data_dir = tmp_path_factory.mktemp("lumina-data")
    with pytest.MonkeyPatch.context() as patch:
        # The DB path and the static downloads mount are resolved at app import.
        patch.setenv("LUMINA_DATA_DIR", str(data_dir))
        patch.setitem(sys.modules, "keyboard", None)
        if not request.config.getoption("--run-live"):
            import utils

            get_resource_path = utils.get_resource_path

            def local_resource_path(name):
                if name == "bgutil_server":
                    return str(data_dir / name)
                return get_resource_path(name)

            patch.setattr(utils, "get_resource_path", local_resource_path)
        yield data_dir
