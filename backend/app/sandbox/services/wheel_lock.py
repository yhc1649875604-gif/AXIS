"""Shared exact input syntax and pip invocation for disconnected installation."""

import re
from packaging.utils import canonicalize_name
from packaging.version import Version

PIN = re.compile(r'[a-z0-9][a-z0-9-]{0,100}==[0-9][a-zA-Z0-9.!+_-]{0,63}')


def validated_pins(pins):
    names = set()
    result = []
    for pin in pins:
        if not PIN.fullmatch(pin):
            raise ValueError('依赖须使用包名==精确版本')
        name, version = pin.split('==', 1)
        name = canonicalize_name(name)
        if name in names:
            raise ValueError('依赖包名不可重复')
        names.add(name)
        result.append(f'{name}=={Version(version)}')
    return sorted(result)


def install_command(source, lock, destination):
    return (
        'PIP_CONFIG_FILE=/dev/null python -IB -m pip --isolated --disable-pip-version-check '
        'install --no-cache-dir --no-index --require-hashes --only-binary=:all: '
        '--ignore-installed --no-compile '
        f'--find-links {source} --target {destination} -r {lock}'
    )
