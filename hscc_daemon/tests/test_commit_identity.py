"""Unit tests for the commit-identity policy (the Co-authored-by builder).

Card case (t_94624773): feed the builder a mixed set — pom11, a role, the
local-account shape, a stranger — and only pom11 + roles survive.
"""

from hscc_daemon import commit_identity as ci


def test_pom11_identity_allowed_both_public_emails():
    assert ci.is_allowed_identity(
        "pom11", "parsecoriginalmastercraft@gmail.com")
    assert ci.is_allowed_identity(
        "pom11", "60760299+pom11@users.noreply.github.com")


def test_pom11_with_a_foreign_email_not_allowed():
    # name AND email must both belong: a pom11-named identity with a
    # stranger's email is not the operator's identity.
    assert not ci.is_allowed_identity("pom11", "stranger@example.com")


def test_known_role_names_reads_the_repo_roles():
    roles = ci.known_role_names()
    assert {"backend-engineer", "ios-engineer", "worker"} <= roles


def test_role_identity_allowed_regardless_of_email_domain():
    assert ci.is_allowed_identity("backend-engineer", "backend-engineer@hscc.local")
    assert ci.is_allowed_identity("ios-engineer", "ios@anything.invalid")


def test_stranger_and_local_shapes_blocked():
    assert not ci.is_allowed_identity("someaccount", "someaccount@example.com")
    assert not ci.is_allowed_identity("Some One", "some.one@example.com")


def test_filter_co_authors_keeps_only_pom11_and_roles():
    mixed = [
        ("pom11", "parsecoriginalmastercraft@gmail.com"),
        ("pom11", "60760299+pom11@users.noreply.github.com"),
        ("backend-engineer", "backend-engineer@hscc.local"),
        ("someone", "someone@users.noreply.github.com"),
        ("Some Stranger", "stranger@example.com"),
    ]
    assert ci.filter_co_authors(mixed) == mixed[:3]
    assert ci.disallowed_identities(mixed) == mixed[3:]


def test_unknown_roles_dir_answers_empty_never_raises(tmp_path):
    assert ci.known_role_names(str(tmp_path / "nowhere")) == frozenset()
