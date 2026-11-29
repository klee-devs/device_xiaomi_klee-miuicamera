#!/usr/bin/env python3
#
# SPDX-FileCopyrightText: 2026 Solo Saravanan
# SPDX-License-Identifier: Apache-2.0
#

"""Repack MiuiCamera.apk with compressed native libraries.

MiuiCamera sets android:extractNativeLibs=false and ships every
lib/arm64-v8a/*.so entry STORED in the zip. Flipping that one manifest
boolean to true lets those libraries be deflated without touching smali,
resources, or any camera feature. The blob is unsigned, so no signature
is invalidated.
"""

import os
import shutil
import struct
import subprocess
import tempfile
import zipfile
from typing import Any

MANIFEST = 'AndroidManifest.xml'
LIB_PREFIX = 'lib/'
SIGNATURE_SUFFIXES = ('.SF', '.RSA', '.DSA', '.EC')


def _u16(data: bytes, offset: int) -> int:
    return struct.unpack_from('<H', data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from('<I', data, offset)[0]


def _pool_strings(data: bytes, start: int, header_size: int) -> list[str]:
    count = _u32(data, start + 8)
    flags = _u32(data, start + 16)
    strings_start = _u32(data, start + 20)
    utf8 = bool(flags & 0x100)
    offsets = [_u32(data, start + header_size + 4 * i) for i in range(count)]

    strings = []
    for offset in offsets:
        pos = start + strings_start + offset
        if utf8:
            length = data[pos]
            pos += 1
            if length & 0x80:
                length = ((length & 0x7f) << 8) | data[pos]
                pos += 1
            size = data[pos]
            pos += 1
            if size & 0x80:
                size = ((size & 0x7f) << 8) | data[pos]
                pos += 1
            strings.append(bytes(data[pos:pos + size]).decode('utf-8', 'replace'))
        else:
            length = _u16(data, pos)
            pos += 2
            if length & 0x8000:
                length = ((length & 0x7fff) << 16) | _u16(data, pos)
                pos += 2
            strings.append(bytes(data[pos:pos + 2 * length]).decode('utf-16le', 'replace'))

    return strings


def _patch_manifest(data: bytes) -> bytes:
    manifest = bytearray(data)
    attr_name = 'extractNativeLibs'
    name_index = None
    found = 0

    offset = 8
    while offset + 8 <= len(manifest):
        chunk_type = _u16(manifest, offset)
        header_size = _u16(manifest, offset + 2)
        chunk_size = _u32(manifest, offset + 4)
        if chunk_size < 8:
            break

        if chunk_type == 0x0001 and name_index is None:
            strings = _pool_strings(manifest, offset, header_size)
            if attr_name not in strings:
                raise RuntimeError(f'{attr_name} missing from manifest string pool')
            name_index = strings.index(attr_name)

        if chunk_type == 0x0102 and name_index is not None:
            attr_start = _u16(manifest, offset + 16 + 8)
            attr_size = _u16(manifest, offset + 16 + 10)
            attr_count = _u16(manifest, offset + 16 + 12)
            for i in range(attr_count):
                attr = offset + 16 + attr_start + i * attr_size
                if _u32(manifest, attr + 4) != name_index:
                    continue
                found += 1
                if manifest[attr + 15] != 0x12:  # TYPE_INT_BOOLEAN
                    raise RuntimeError('extractNativeLibs is not a boolean attribute')
                value = _u32(manifest, attr + 16)
                if value == 0:
                    struct.pack_into('<I', manifest, attr + 16, 0xffffffff)
                elif value != 0xffffffff:
                    raise RuntimeError(f'unexpected extractNativeLibs value: {value:#x}')

        offset += chunk_size

    if name_index is None:
        raise RuntimeError('manifest string pool not found')
    if found != 1:
        raise RuntimeError(f'expected one extractNativeLibs attribute, found {found}')

    return bytes(manifest)


def _zipalign_path() -> str:
    path = shutil.which('zipalign')
    if path:
        return path

    top = os.environ.get('ANDROID_BUILD_TOP')
    if top:
        path = os.path.join(top, 'out/host/linux-x86/bin/zipalign')
        if os.access(path, os.X_OK):
            return path

    raise RuntimeError('zipalign not found in PATH or ANDROID_BUILD_TOP')


def blob_fixup(ctx: Any, file: Any, file_path: str) -> None:
    apk = file_path
    zipalign = _zipalign_path()
    mode = os.stat(apk).st_mode

    with tempfile.TemporaryDirectory(dir=os.path.dirname(apk)) as tmp:
        packed = os.path.join(tmp, 'MiuiCamera.packed.apk')
        aligned = os.path.join(tmp, 'MiuiCamera.apk')

        with zipfile.ZipFile(apk, 'r') as source:
            names = source.namelist()
            signed = any(
                name == 'META-INF/MANIFEST.MF'
                or (name.startswith('META-INF/') and name.endswith(SIGNATURE_SUFFIXES))
                for name in names
            )
            if signed:
                raise RuntimeError('refusing to repack a signed APK')

            manifest = _patch_manifest(source.read(MANIFEST))

            with zipfile.ZipFile(packed, 'w') as target:
                target.comment = source.comment
                for info in source.infolist():
                    data = manifest if info.filename == MANIFEST else source.read(info.filename)
                    entry = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                    entry.compress_type = (
                        zipfile.ZIP_DEFLATED
                        if info.filename.startswith(LIB_PREFIX)
                        else info.compress_type
                    )
                    entry.external_attr = info.external_attr
                    entry.create_system = info.create_system
                    level = 9 if entry.compress_type == zipfile.ZIP_DEFLATED else None
                    target.writestr(entry, data, compresslevel=level)

        subprocess.check_call([zipalign, '-f', '-p', '4', packed, aligned])
        os.chmod(aligned, mode)
        os.replace(aligned, apk)