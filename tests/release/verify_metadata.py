"""Published release entries must describe the actual colocated artifacts."""
import hashlib
import json
import tarfile
from pathlib import Path

if not __debug__:
    raise SystemExit('Release verification requires Python assertions')

output = Path('zig-out/release')
release = json.loads((output / 'release.json').read_text())
protobuf = json.loads((output / 'protobuf.json').read_text())
assert release['protobuf'] == protobuf
assert protobuf['version'] == protobuf['generator_version']
assert protobuf['roc_revision'] == Path('.roc-revision').read_text().strip()
manifest = Path('libraries/roc-protobuf/compatibility.json')
expected_protobuf = json.loads(manifest.read_text())
assert {key: protobuf[key] for key in expected_protobuf} == expected_protobuf
with tarfile.open(output / protobuf['source']['file']) as archive:
    assert json.load(archive.extractfile(manifest.as_posix())) == expected_protobuf
for kind in ('wire', 'source'):
    item = protobuf[kind]
    artifact = output / item['file']
    assert item['url'].endswith('/' + item['file'])
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == item['sha256']
assert protobuf['wire']['unpacked_bytes'] <= protobuf['max_unpacked_bytes']
notes = (output / 'release-notes.md').read_text()
assert protobuf['wire']['url'] in notes and protobuf['source']['url'] in notes
print('PASS Protobuf release metadata and artifact hashes')

contract = json.loads(Path('integrations/compatibility.json').read_text())
assert release['version'] == contract['core']['version']
official = {item['name']: item for item in contract['integrations']
            if item['package_root'].startswith('integrations/')}
published = release['integrations']
assert len(published) == len(official)
assert {item['name'] for item in published} == set(official)
for item in published:
    expected = official[item['name']]
    assert item['version'] == expected['version']
    assert item['platform_versions'] == expected['platform_versions']
    assert 0 < item['unpacked_bytes'] <= expected['max_unpacked_bytes']
for item in [release['platform'], *published]:
    assert item['url'].endswith('/' + item['file'])
    assert hashlib.sha256((output / item['file']).read_bytes()).hexdigest() == item['sha256']
    assert item['url'] in notes
print('PASS platform and integration release metadata and artifact hashes')
