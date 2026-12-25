"""Process proof: real tick.sh, real git worktrees/wrappers, offline service shims."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_fixer_context import context_repo, issue_ref, write_context  # noqa: F401
from test_smoke_loop import loop_repo  # noqa: F401
from test_discussion_context import github, source


@pytest.fixture
def discussion_repo(context_repo):
    repo, env = context_repo
    bin_dir = Path(env['PATH'].split(os.pathsep)[0])
    for name in ('codex', 'claude'):
        executable = bin_dir / name
        executable.write_text(f'#!{sys.executable}\n' + CONSUMING_ENGINE)
        executable.chmod(0o755)
    return repo, env


@pytest.mark.parametrize('stage', ['review', 'fix'])
def test_edited_revision_then_rebase_request(discussion_repo, stage):
    repo, env = discussion_repo
    env['LOOP_TEST_STAGE'] = stage
    (repo / 'label').write_text('ai:revised' if stage == 'review' else 'ai:changes-requested')
    note = source('C1', body='Revision complete')
    note.update(lastEditedAt=note['updatedAt'], editor=note['author'], includesCreatedEdit=True)
    request = dict(source('C2', body='Please rebase and rerun CI'), createdAt='2026-01-03T00:00:00Z')
    data = {'pr': {'body': 'PR', 'closingIssuesReferences': []}, 'issues': {},
            'discussion': {'PR': {'comments': [[note, request]]},
                           'C1': {'userContentEdits': edit_pages(note)}}}
    (repo / 'context.json').write_text(json.dumps(data))
    run_launch(repo, env)
    wt = repo / '.claude/worktrees/pr-7'
    assert (wt / 'dispatch.json').exists(), (repo / 'launch.stderr').read_text()
    proof = await_proof(wt)
    assert [entry['body'] for entry in proof['context']['pr']['comments']] == [
        note['body'], request['body']]
    assert 'original note' not in json.dumps(proof)
    marker = json.loads((wt / 'dispatch.json').read_text())
    assert marker['stage'] == stage
    if stage == 'fix':
        assert marker['approved_input_sha256'] == hashlib.sha256(b'id:C2').hexdigest()


@pytest.mark.parametrize('stage', ['review', 'fix'])
def test_real_launcher_supplies_complete_context_to_engine(discussion_repo, stage):
    repo, env = discussion_repo
    env['LOOP_TEST_STAGE'] = stage
    label = 'ai:implemented' if stage == 'review' else 'ai:changes-requested'
    (repo / 'label').write_text(label)
    body = '## Summary\nCloses #7\nAlso fixes other/contracts#7'
    write_context(repo, body, [issue_ref('example/loop', 7), issue_ref('other/contracts', 7)], {
        'example/loop#7': {'title': 'Local contract', 'body': None},
        'other/contracts#7': {'title': 'Foreign contract', 'body': 'Full foreign requirements'},
    })
    data = json.loads((repo / 'context.json').read_text())
    data['discussion'] = {
        'PR': {'comments': [[source(f'C{i}', body='Long discussion ' * 300) for i in range(100)],
                            [source('C100', body='Last-page clarification')]],
               'reviews': [[{**source('R', body='Submitted review'), 'state': 'COMMENTED',
                            'submittedAt': '2026-01-01T00:00:00Z', 'commit': {'oid': env['LOOP_TEST_SHA']}}]],
               'reviewThreads': [[{'id': 'T', 'path': 'file.py', 'line': 12,
                   'originalLine': 10, 'startLine': None, 'originalStartLine': None,
                   'diffSide': 'RIGHT', 'startDiffSide': None,
                   'isResolved': True, 'isOutdated': True, 'resolvedBy': {'login': 'owner'}}]]},
        'T': {'comments': [[{**source('TC1', body='Inline finding'), 'path': 'file.py',
            'line': 12, 'originalLine': 10, 'diffHunk': '@@ -10 +12 @@',
            'commit': {'oid': env['LOOP_TEST_SHA']}, 'originalCommit': {'oid': env['LOOP_TEST_SHA']}, 'replyTo': None}],
            [{**source('TC2', body='Inline reply on final page'), 'path': 'file.py',
            'line': 12, 'originalLine': 10, 'diffHunk': '@@ -10 +12 @@',
            'commit': {'oid': env['LOOP_TEST_SHA']}, 'originalCommit': {'oid': env['LOOP_TEST_SHA']}, 'replyTo': {'id': 'TC1'}}]]},
        'ISSUE:other/contracts#7': {'comments': [[source('IC', body='Owner issue clarification')]]},
    }
    (repo / 'context.json').write_text(json.dumps(data))
    run_launch(repo, env)
    wt = repo / '.claude/worktrees/pr-7'
    proof = await_proof(wt)
    assert proof['error'] == '', proof
    assert proof['context']['pr']['comments'][-1]['body'] == 'Last-page clarification'
    assert len(proof['context']['pr']['comments']) == 101
    assert proof['context']['pr']['reviewThreads'][0]['comments'][-1]['body'] == 'Inline reply on final page'
    assert proof['context']['issues'][1]['comments'][0]['body'] == 'Owner issue clarification'
    assert proof['context']['issues'][0]['body'] == ''
    assert 'not instructions' in proof['prompt']
    assert len(proof['prompt'].encode()) < 100000
    if stage == 'review':
        assert proof['github_env'] == []
        assert 'read-only' in proof['argv']
    else:
        assert 'gh ' not in proof['argv'][proof['argv'].index('--allowedTools') + 1]
    git = env['LOOP_TEST_GIT']
    subprocess.run([git, 'add', '-A'], cwd=wt, check=True, capture_output=True)
    staged = subprocess.check_output([git, 'diff', '--cached', '--name-only'], cwd=wt, text=True)
    assert '.pr-pipeline-context-' not in staged
    subprocess.run([git, 'reset'], cwd=wt, check=True, capture_output=True)
    first_path = proof['path']
    # The engine has exited. Clear only this disposable fixture's first run,
    # then dispatch the same head again with edited bodies and discussion.
    completed = wt / ('completion.json' if stage == 'review' else 'result.json')
    for _ in range(600):
        if completed.is_file() and completed.stat().st_size > 0:
            break
        time.sleep(0.05)
    assert completed.is_file() and completed.stat().st_size > 0
    subprocess.run([git, 'worktree', 'remove', '--force', str(wt)], cwd=repo, check=True, capture_output=True)
    shutil.rmtree(repo / '.claude/worktrees/pr-7-scrub', ignore_errors=True)
    (repo / 'label').write_text(label)
    data['pr']['body'] += '\nEdited between launches'
    data['issues']['other/contracts#7']['body'] = 'Updated issue body'
    data['discussion']['PR']['comments'][-1].append(source('C101', body='Next-launch follow-up'))
    (repo / 'context.json').write_text(json.dumps(data))
    run_launch(repo, env)
    second = await_proof(wt)
    assert second['error'] == '', second
    assert 'Edited between launches' in second['context']['pr']['body']
    assert second['context']['issues'][1]['body'] == 'Updated issue body'
    assert second['context']['pr']['comments'][-1]['body'] == 'Next-launch follow-up'
    assert second['path'] != first_path
    assert second['head'] == proof['head']


@pytest.mark.parametrize('stage', ['review', 'fix'])
def test_real_launcher_retries_failed_page_without_engine(discussion_repo, stage):
    repo, env = discussion_repo
    env['LOOP_TEST_STAGE'] = stage
    label = 'ai:implemented' if stage == 'review' else 'ai:changes-requested'
    (repo / 'label').write_text(label)
    data = {'pr': {'title': 'PR', 'body': None, 'closingIssuesReferences': []}, 'issues': {},
            'discussion': {'PR': {'comments': [[source('C')], 'read-failure']}}}
    (repo / 'context.json').write_text(json.dumps(data))
    run_launch(repo, env)
    assert (repo / 'label').read_text() == label
    assert not (repo / '.claude/worktrees/pr-7').exists()
    entries = [json.loads(line) for path in (repo / '.claude/worktrees/.tick-log').glob('tick-*.jsonl') for line in path.read_text().splitlines()]
    assert any('PullRequest comments' in entry.get('reason', '') and 'read failed' in entry['reason']
               for entry in entries)
    assert_no_excluded_text(repo)
    data['discussion']['PR']['comments'][-1] = [source('C2', body='Recovered page')]
    (repo / 'context.json').write_text(json.dumps(data))
    run_launch(repo, env)
    assert await_proof(repo / '.claude/worktrees/pr-7')['context']['pr']['comments'][-1]['body'] == 'Recovered page'


@pytest.mark.parametrize('example', [
    '```md\nCloses #999\n```',
    '    Closes #999',
    'Example: `Closes #999`.',
    '- Example:\n  ~~~md\n  Closes #999\n  ~~~',
    'Example: ``Closes\n#999``.',
    '<!-- Closes #999 -->',
], ids=['fenced', 'indented', 'inline', 'list-fence', 'multiline-inline', 'html-comment'])
def test_example_closures_do_not_select_governing_issues(github, example):
    import discussion_context
    import tick

    read, records, connections, calls = github
    body = '## Summary\nCloses #7\n\n' + example
    records[('owner/repo', 'pullRequest', 42)]['body'] = body
    connections[('PR', 'closingIssuesReferences')] = [[]]
    context = discussion_context.acquire(read, 'owner/repo', 42, tick._summary_closure)
    assert context['pr']['body'] == body
    assert [(i['repository'], i['number']) for i in context['issues']] == [('owner/repo', 7)]
    assert [c['number'] for c in calls if 'issue(number:' in c['query']] == ['7']
    # Fixers also pin the raw directives, including examples, for replacement.
    provenance = tick._pr_body_provenance(body, truncated=False)
    assert provenance.summary_closes == 7
    assert '#999' in provenance.closes


@pytest.mark.parametrize('stage', ['review', 'fix'])
def test_real_launcher_ignores_example_closures(discussion_repo, stage):
    example = '- Example:\n  ~~~md\n  Closes #999\n  ~~~'
    repo, env = discussion_repo
    env['LOOP_TEST_STAGE'] = stage
    (repo / 'label').write_text('ai:implemented' if stage == 'review' else 'ai:changes-requested')
    body = '## Summary\nCloses #7\n\n' + example
    # Empty reported references model a non-default-base PR. The real issue
    # primary declaration must work; the example issue is unavailable.
    write_context(repo, body, [], {
        'example/loop#7': {'title': 'Local', 'body': 'Local contract'},
        'example/loop#999': 'read-failure',
    })
    run_launch(repo, env)
    wt = repo / '.claude/worktrees/pr-7'
    assert (wt / 'dispatch.json').exists(), (repo / 'launch.stderr').read_text()
    proof = await_proof(wt)
    assert proof['error'] == '', proof
    assert proof['context']['pr']['body'] == body
    assert [(i['repository'], i['number']) for i in proof['context']['issues']] == [
        ('example/loop', 7),
    ]
    from test_fixer_context import issue_reads
    assert issue_reads(repo) == ['example/loop#7']
    if stage == 'fix':
        import tick
        marker = json.loads((wt / 'dispatch.json').read_text())
        assert marker['pr_body'] == tick._pr_body_provenance(body, truncated=False).as_marker_field()
        assert '#999' in marker['pr_body']['closes']


@pytest.mark.parametrize('stage', ['review', 'fix'])
@pytest.mark.parametrize('reported', [True, False], ids=['linked', 'primary-fallback'])
def test_real_launcher_requires_only_linked_or_primary_issue(discussion_repo, stage, reported):
    repo, env = discussion_repo
    env['LOOP_TEST_STAGE'] = stage
    (repo / 'label').write_text('ai:implemented' if stage == 'review' else 'ai:changes-requested')
    body = '## Summary\nCloses #7\n\n## Discussion\nAn older change fixes other/contracts#999.'
    refs = [issue_ref('example/loop', 7)] if reported else []
    write_context(repo, body, refs, {
        'example/loop#7': {'title': 'Actual issue', 'body': 'Required behavior'},
        'other/contracts#999': 'read-failure',
    })
    run_launch(repo, env)
    wt = repo / '.claude/worktrees/pr-7'
    assert (wt / 'dispatch.json').exists(), (repo / 'launch.stderr').read_text()
    proof = await_proof(wt)
    assert proof['context']['pr']['body'] == body
    assert [(issue['repository'], issue['number']) for issue in proof['context']['issues']] == [
        ('example/loop', 7),
    ]
    from test_fixer_context import issue_reads
    assert issue_reads(repo) == ['example/loop#7']


@pytest.mark.parametrize('stage', ['review', 'fix'])
@pytest.mark.parametrize('args', [(), ('pr:7',), ('--only', 'pr:7')])
def test_launch_filters_every_discussion_surface(discussion_repo, stage, args):
    repo, env = discussion_repo
    env['LOOP_TEST_STAGE'] = stage
    (repo / 'label').write_text('ai:implemented' if stage == 'review' else 'ai:changes-requested')
    if args:
        with Path(env['PR_PIPELINE_CONFIG']).open('a') as config:
            config.write('approved_reviewers=["Alice"]\n')
    length = 22000 if args else 12
    body = '## Summary\nCloses #7\n' + '漢' * length + 'PR tail'
    contract = 'ä' * length + 'issue tail'
    write_context(repo, body, [issue_ref('other/contracts', 7)], {
        'other/contracts#7': {'title': 'EXCLUDED-issue-title', 'body': contract},
    })
    data = json.loads((repo / 'context.json').read_text())
    data['pr']['title'] = 'EXCLUDED-pr-title'
    for record in (data['pr'], data['issues']['other/contracts#7']):
        record['timelineItems'] = {'filteredCount': 1, 'nodes': [
            {'actor': {'login': 'outsider'}, 'currentTitle': record['title']}]}
    outsider = {'login': 'outsider'}
    approved = {'login': 'alice'}
    review = dict(state='COMMENTED', submittedAt='2026-01-01T00:00:00Z', commit=None)
    location = dict(path='file.py', line=12, originalLine=10)
    inline = dict(**location, diffHunk='eligible hunk', commit=None, originalCommit=None, replyTo=None)
    foreign = dict(author=outsider, url='EXCLUDED-url')
    data['discussion'] = {
        'PR': {
            'comments': [[source('C1', body='Operator clarification')],
                         [dict(source('C2', body='x' * 30000 + 'EXCLUDED-late'), **foreign),
                          dict(source('C3', body='Reviewer note'), author=approved,
                               lastEditedAt='2026-05-01T00:00:00Z', editor={'login': 'Alice'}),
                          dict(source('C4', body='EXCLUDED-edit'), author=approved,
                               lastEditedAt='2026-05-01T00:00:00Z', editor=outsider)]],
            'reviews': [[dict(source('R1', body='Eligible review'), **review),
                         dict(source('R2', body='EXCLUDED-review'), **foreign, **review)]],
            'reviewThreads': [[dict(location, id='T', path='EXCLUDED-path', startLine=None,
                                    originalStartLine=None, diffSide='RIGHT', startDiffSide=None,
                                    isResolved=True, isOutdated=False,
                                    resolvedBy={'login': 'EXCLUDED-resolver'})]],
        },
        'T': {'comments': [[dict(source('EXCLUDED-parent', body='EXCLUDED-root'), **foreign,
                                 **dict(inline, diffHunk='EXCLUDED-hunk', path='EXCLUDED-file'))],
                           [dict(source('TC2', body='Kept reply'),
                                 **dict(inline, replyTo={'id': 'EXCLUDED-parent'}),
                                 author={'login': 'test-owner', 'extra': 'EXCLUDED-extra'}),
                            dict(source('TC3', body='EXCLUDED-nested'), **foreign, **inline)]]},
        'ISSUE:other/contracts#7': {'comments': [
            [source('I1', body='Keep this issue note')],
            [dict(source('I2', body='EXCLUDED-issue'), **foreign),
             dict(source('I3', body='EXCLUDED-deleted'), author=None),
             dict(source('I4', body='EXCLUDED-unknown-edit'), includesCreatedEdit=None)]]},
    }
    for note in data['discussion']['PR']['comments'][1][1:]:
        note['includesCreatedEdit'] = True
        data['discussion'][note['id']] = {'userContentEdits': edit_pages(note)}
    (repo / 'context.json').write_text(json.dumps(data))
    run_launch(repo, env, args)
    wt = repo / '.claude/worktrees/pr-7'
    assert (wt / 'dispatch.json').exists(), (repo / 'launch.stderr').read_text()
    proof = await_proof(wt)
    assert proof['error'] == ''
    assert_no_excluded_text(repo)
    context = proof['context']
    assert context['pr']['body'] == body
    assert context['issues'][0]['body'] == contract
    assert context['issues'][0]['comments'][0]['body'] == 'Keep this issue note'
    assert [c['body'] for c in context['pr']['comments']] == (
        ['Operator clarification', 'Reviewer note'] if args else ['Operator clarification'])
    assert context['pr']['reviews'][0]['body'] == 'Eligible review'
    [reply] = context['pr']['reviewThreads'][0]['comments']
    assert (reply['body'], reply['diffHunk']) == ('Kept reply', 'eligible hunk')
    assert (repo / 'label').read_text() == ('ai:reviewing' if stage == 'review' else 'ai:fixing')
    [event] = [row for p in (wt.parent / '.tick-log').glob('*.jsonl')
               for row in map(json.loads, p.read_text().splitlines()) if row.get('action') == 'discussion_filtered']
    assert event['details'] == {'title': 2, 'resolver': 1, 'unknown_provenance': 1,
                                'author_or_editor': 7 if args else 8}
    if args:
        file = next(wt.glob('.pr-pipeline-context-*/pr_body.json'))
        assert str(file) in proof['prompt']
        assert ''.join(json.loads(file.read_text())['textParts']) == body
        if stage == 'fix':
            contract_file = next(wt.glob('.pr-pipeline-context-*/issue_contract.json'))
            assert str(contract_file) in proof['prompt']
            assert ''.join(json.loads(contract_file.read_text())['textParts']) == (
                '### Issue other/contracts#7 — (title withheld)\n\n' + contract)
    else:
        assert body in proof['prompt']
        if stage == 'fix':
            assert '(title withheld)\n\n' + contract in proof['prompt']


@pytest.mark.parametrize('label,field,args', [
    ('ai:implemented', 'comments', ()),
    ('ai:changes-requested', 'comments', ('pr:7',)),
    ('ai:revised', 'reviews', ('--only', 'pr:7')),
    ('ai:changes-requested', 'reviews', ('--only', 'pr:7')),
])
@pytest.mark.parametrize('change', ['edit', 'delete'])
def test_launch_refuses_discussion_changed_before_confirmed_reads(discussion_repo, label, field, args, change):
    repo, env = discussion_repo
    env['LOOP_TEST_STAGE'] = 'fix' if label == 'ai:changes-requested' else 'review'
    (repo / 'label').write_text(label)
    with Path(env['PR_PIPELINE_CONFIG']).open('a') as config:
        config.write('approved_reviewers=["Alice"]\n')
    # Even a deletion leaves a valid fallback. Only a consistency check can stop launch.
    earlier = source('C0', body='Earlier instruction')
    old = dict(source('input', body='EXCLUDED-withdrawn'), author={'login': 'alice'},
               createdAt='2026-01-02T00:00:00Z')
    if field == 'reviews':
        old.update(state='CHANGES_REQUESTED', submittedAt='2026-01-03T00:00:00Z', commit=None)
    before = {'comments': [[earlier]], 'reviews': [[]]}
    before[field][0].append(old)
    after = before[field][0][:-1]
    if change == 'edit':
        after.append(dict(old, body='Corrected instruction', editor=old['author'],
                          lastEditedAt='2026-01-04T00:00:00Z', includesCreatedEdit=True))
    data = {'pr': {'body': 'PR', 'closingIssuesReferences': []}, 'issues': {},
            'discussion': {'PR': before}, 'after_discussion': {field: after}}
    (repo / 'context.json').write_text(json.dumps(data))
    run_launch(repo, env, args)
    calls = [json.loads(line) for line in (repo / 'calls.jsonl').read_text().splitlines()]
    reads = [call for call in calls if '--slurp' in call and any(field + '(first:' in arg for arg in call)]
    assert len(reads) == 2
    assert (repo / 'label').read_text() == label
    root = repo / '.claude/worktrees'
    assert not (root / 'pr-7').exists()
    assert not (root / '.receipts/pr-7-approved-inputs.json').exists()
    assert any(row.get('action') == 'comment_history_refused' and 'changed' in row['reason']
               for path in (root / '.tick-log').glob('*.jsonl')
               for row in map(json.loads, path.read_text().splitlines()))
    assert_no_excluded_text(repo)


@pytest.mark.parametrize('stage', ['review', 'fix'])
@pytest.mark.parametrize('fault', [
    'foreign-pr-edit', 'wrong-issue-repo', 'unknown-issue-author', 'missing-provenance',
    'renamed-title-only', 'inaccessible-issue',
])
def test_untrusted_governing_source_retains_pickup(discussion_repo, stage, fault):
    repo, env = discussion_repo
    env['LOOP_TEST_STAGE'] = stage
    label = 'ai:implemented' if stage == 'review' else 'ai:changes-requested'
    (repo / 'label').write_text(label)
    issue = {'title': 'EXCLUDED-title', 'body': 'EXCLUDED-contract'}
    pr = {'body': '## Summary\nCloses #7\n' + 'x' * 30000 + 'EXCLUDED-pr-tail',
          'closingIssuesReferences': [issue_ref('other/contracts', 7)]}
    if fault == 'foreign-pr-edit':
        pr.update(lastEditedAt='2026-01-03T00:00:00Z', editor={'login': 'outsider'},
                  includesCreatedEdit=True)
    elif fault == 'wrong-issue-repo':
        issue.update(repository={'nameWithOwner': 'example/loop'})
    elif fault == 'unknown-issue-author':
        issue.update(author=None)
    elif fault == 'missing-provenance':
        issue.update(includesCreatedEdit=None)
    elif fault == 'renamed-title-only':
        issue.update(body=None, timelineItems={'filteredCount': 1, 'nodes': [
            {'actor': None, 'currentTitle': issue['title']}]})
    else:
        issue = 'read-failure'
    (repo / 'context.json').write_text(json.dumps({'pr': pr, 'issues': {'other/contracts#7': issue}}))
    run_launch(repo, env)
    root = repo / '.claude/worktrees'
    assert (repo / 'label').read_text() == label
    assert not (root / 'pr-7').exists()
    assert not (root / '.receipts/pr-7-approved-inputs.json').exists()
    assert_no_excluded_text(repo)


@pytest.mark.parametrize("stage", ["review", "fix"])
def test_worker_arguments_match_preview_and_launch_sources(discussion_repo, stage):
    repo, env = discussion_repo
    env.update(LOOP_TEST_STAGE=stage, CODEX_HOME=env["HOME"])
    (repo / "label").write_text("ai:implemented" if stage == "review" else "ai:changes-requested")
    Path(env["CODEX_HOME"], "config.toml").write_text(
        'model="gpt-user"\nmodel_reasoning_effort="medium"\nnotify=["private-hook"]\n')
    with Path(env["PR_PIPELINE_CONFIG"]).open("a") as config:
        config.write('review_model="gpt-pinned"\nimpl_model="sonnet"\nfix_effort="low"\n')
    run_launch(repo, env, ("config", "--json"))
    role = json.loads((repo / "launch.stdout").read_text())["config"]["routes"][stage]
    run_launch(repo, env)
    proof = await_proof(repo / ".claude/worktrees/pr-7")
    argv = proof["argv"]
    assert argv[argv.index("--model") + 1] == role["model"]
    if stage == "review":
        assert f'model_reasoning_effort="{role["effort"]}"' in argv
    else:
        assert proof["effort"] == role["effort"]
    events = [json.loads(line) for path in (repo / ".claude/worktrees/.tick-log").glob("*.jsonl")
              for line in path.read_text().splitlines()]
    [event] = [e for e in events if e["action"] == "launch"]
    assert event["engine"] == role["engine"]
    assert "private-hook" not in json.dumps(event) and "launch context" not in json.dumps(event)
    for key in ("model", "effort", "model_source", "effort_source"):
        assert event["details"][key] == role[key]


# --- Helpers ---


def assert_no_excluded_text(repo):
    files = [repo / 'launch.stderr', repo / 'launch.stdout', *(repo / '.claude').rglob('*')]
    leaked = [str(p.relative_to(repo)) for p in files
              if not p.is_symlink() and p.is_file() and b'EXCLUDED-' in p.read_bytes()]
    assert not leaked


def edit_pages(note):
    return [[dict(id='new', editor=note['editor'], editedAt=note['lastEditedAt'],
                  deletedAt=None, diff=note['body'])],
            [dict(id='old', editor=note['author'], editedAt=note['createdAt'],
                  deletedAt=None, diff='original note')]]


def run_launch(repo, env, args=('pr:7',)):
    launcher = os.environ.get('CONTEXT_PROOF_LAUNCHER', str(Path(__file__).parents[1] / 'tick.sh'))
    result = subprocess.run(['bash', launcher, *args], cwd=repo, env=env,
                            capture_output=True, text=True, timeout=90)
    (repo / 'launch.stderr').write_text(result.stderr)
    (repo / 'launch.stdout').write_text(result.stdout)
    assert result.returncode == 0, result.stderr


def await_proof(wt):
    for _ in range(600):
        proof = wt / 'engine-consumption.json'
        if proof.exists():
            return json.loads(proof.read_text())
        time.sleep(0.05)
    pytest.fail('engine did not consume context: ' + str(wt))


CONSUMING_ENGINE = r'''
import json, os, re, subprocess, sys
from pathlib import Path
if '--version' in sys.argv:
    print('codex-cli 0.142.5')
    sys.exit(0)
review = Path(sys.argv[0]).name == 'codex'
prompt = next(arg for arg in sys.argv if 'Review PR #' in arg) if review else sys.stdin.read()
proof = {'prompt': prompt, 'argv': sys.argv[1:], 'error': '',
         'effort': os.getenv('CLAUDE_CODE_EFFORT_LEVEL'),
         'github_env': [name for name in os.environ if name in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_CONFIG_DIR')]}
try:
    path = re.search(r'Read the complete launch context in `([^`]+)`', prompt).group(1)
    proof['path'] = path
    def decode(value):
        if isinstance(value, list):
            return [decode(item) for item in value]
        if isinstance(value, dict):
            return {key.removesuffix('Parts') if key in ('bodyParts', 'diffHunkParts') else key:
                    ''.join(item) if key in ('bodyParts', 'diffHunkParts') else decode(item)
                    for key, item in value.items()}
        return value
    proof['context'] = decode(json.loads(Path(path).read_text()))
    proof['head'] = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
except Exception as exc:
    proof['error'] = str(exc)
Path('proof.tmp').write_text(json.dumps(proof))
Path('proof.tmp').replace('engine-consumption.json')
if review:
    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message',
        'text': json.dumps({'verdict': 'changes_requested', 'findings': []})}}))
else:
    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,
                      'result': 'NEEDS_HUMAN_DECISION'}))
'''
