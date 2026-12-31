"""Published release entries must describe the actual colocated artifacts."""
import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools'))
from protobuf_distribution import release_helpers

if not __debug__:
    raise SystemExit('Release verification requires Python assertions')

output = Path('zig-out/release')
release = json.loads((output / 'release.json').read_text())
protobuf = json.loads((output / 'protobuf.json').read_text())
assert release['protobuf'] == protobuf
# JSON booleans and floats can compare equal to integers in Python.
for metadata in (release['protobuf'], protobuf):
    assert type(metadata['schema_version']) is int
    assert type(metadata['max_unpacked_bytes']) is int
    assert type(metadata['wire']['unpacked_bytes']) is int
assert protobuf['version'] == protobuf['generator_version']
assert protobuf['roc_revision'] == Path('.roc-revision').read_text().strip()
manifest = Path('libraries/roc-protobuf/compatibility.json')
expected_protobuf = json.loads(manifest.read_text())
assert {key: protobuf[key] for key in expected_protobuf} == expected_protobuf
with tarfile.open(output / protobuf['source']['file']) as archive:
    embedded = json.load(archive.extractfile(manifest.as_posix()))
    assert type(embedded["schema_version"]) is int
    assert type(embedded["max_unpacked_bytes"]) is int
    assert embedded == expected_protobuf
for kind in ('wire', 'source'):
    item = protobuf[kind]
    artifact = output / item['file']
    assert item['url'].endswith('/' + item['file'])
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == item['sha256']
wire = protobuf['wire']
assert 0 < wire['unpacked_bytes'] <= protobuf['max_unpacked_bytes']
notes = (output / 'release-notes.md').read_text()
assert protobuf['wire']['url'] in notes and protobuf['source']['url'] in notes

contract = json.loads(Path('integrations/compatibility.json').read_text())
assert release['version'] == contract['core']['version']
official = {item['name']: item for item in contract['integrations']
            if item['package_root'].startswith('integrations/')}
published = release['integrations']
assert len(published) == len(official)
assert {item['name'] for item in published} == set(official)


def check_package(item, package, extracted, *, standalone=False):
    files = {path.relative_to(extracted) for path in extracted.rglob('*') if path.is_file()}
    sources = {path.relative_to(package): path for path in package.rglob('*.roc')}
    if standalone:
        sources[Path('LICENSE')] = Path('LICENSE')
    assert files == sources.keys(), item['file']
    size = 0
    for name in files:
        source = sources[name].read_bytes()
        if not standalone and name == Path('main.roc'):
            source = source.replace(b'pf: platform "../../../platform/main.roc"',
                                    ('pf: platform "' + release['platform']['url'] + '"').encode())
        assert (extracted / name).read_bytes() == source, (item['file'], name)
        size += len(source)
    assert size == item['unpacked_bytes'], item['file']


archives = [item['file'] for item in [release['platform'], protobuf['wire'], *published]]
assert len(set(archives)) == len(archives)
assert set(archives) == {path.name for path in output.glob('*.tar.zst')}
# Use the selected compiler's Zstandard support, including on GNU tar hosts
# without a separate zstd executable. Roc creates one directory per bundle.
with tempfile.TemporaryDirectory() as directory:
    bundles = [(output / item['file']).absolute() for item in [wire, *published]]
    subprocess.run([release_helpers.roc_compiler(), 'unbundle', *bundles],
                   cwd=directory, stdout=subprocess.DEVNULL, check=True)
    check_package(wire, Path('libraries/roc-protobuf/package'),
                  Path(directory) / wire['file'].removesuffix('.tar.zst'), standalone=True)
    for item in published:
        expected = official[item['name']]
        assert item['version'] == expected['version']
        assert item['platform_versions'] == expected['platform_versions']
        assert type(item['unpacked_bytes']) is int and 0 < item['unpacked_bytes'] <= expected['max_unpacked_bytes']
        extracted = Path(directory) / item['file'].removesuffix('.tar.zst')
        check_package(item, Path(expected['package_root']).parent, extracted)
for item in [release['platform'], *published]:
    assert item['url'].endswith('/' + item['file'])
    assert hashlib.sha256((output / item['file']).read_bytes()).hexdigest() == item['sha256']
    assert item['url'] in notes
print('PASS Protobuf, platform and integration release metadata and artifact hashes')
