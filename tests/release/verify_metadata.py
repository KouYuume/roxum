"""Published release entries must describe the actual colocated artifacts."""
import hashlib
import json
import subprocess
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


# Python 3.13 tarfile cannot read the Zstandard bundles produced by Roc.
def check_package(item, package):
    archive = output / item['file']
    files = subprocess.check_output(['tar', '-tf', archive], text=True).splitlines()
    assert sorted(files) == sorted(str(path.relative_to(package)) for path in package.rglob('*.roc')), item['name']
    size = 0
    for name in files:
        source = (package / name).read_bytes()
        if name == 'main.roc':
            source = source.replace(b'pf: platform "../../../platform/main.roc"',
                                    ('pf: platform "' + release['platform']['url'] + '"').encode())
        assert subprocess.check_output(['tar', '-xOf', archive, name]) == source, (item['name'], name)
        size += len(source)
    assert size == item['unpacked_bytes'], item['name']


archives = [item['file'] for item in [release['platform'], protobuf['wire'], *published]]
assert len(set(archives)) == len(archives)
assert set(archives) == {path.name for path in output.glob('*.tar.zst')}
for item in published:
    expected = official[item['name']]
    assert item['version'] == expected['version']
    assert item['platform_versions'] == expected['platform_versions']
    assert 0 < item['unpacked_bytes'] <= expected['max_unpacked_bytes']
    check_package(item, Path(expected['package_root']).parent)
for item in [release['platform'], *published]:
    assert item['url'].endswith('/' + item['file'])
    assert hashlib.sha256((output / item['file']).read_bytes()).hexdigest() == item['sha256']
    assert item['url'] in notes
print('PASS platform and integration release metadata and artifact hashes')
