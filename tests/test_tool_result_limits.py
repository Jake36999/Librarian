import pytest

from resource_librarian.tool_result_limits import external_result_limit


@pytest.mark.parametrize("window, expected", [
    (None, 24000), (131072, 24000), (200000, 24000),
    (1048576, 125829), (10000000, 160000),
])
def test_core_result_limit_does_not_depend_on_optional_mcp(window, expected):
    assert external_result_limit(window) == expected
