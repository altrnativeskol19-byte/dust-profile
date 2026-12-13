#!/usr/bin/env python3
"""Export an offline, metadata-only profile of one explicitly selected corpus."""

import argparse
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import sys


MIN_GROUP = 20
KIB = 1024
MIB = KIB**2
GIB = KIB**3
SIZE_CUTS = (1, 16 * KIB, 256 * KIB, 4 * MIB, 64 * MIB, GIB, 16 * GIB)
DEPTH_CUTS = (2, 4, 8)
LOCAL_FILESYSTEMS = frozenset("""
    bcachefs btrfs exfat ext2 ext3 ext4 f2fs fuseblk hfsplus iso9660 jfs
    msdos ntfs ntfs3 overlay ramfs reiserfs squashfs tmpfs ubifs udf vfat xfs zfs
""".split())


class UserError(Exception):
    """Fixed diagnostic safe to print without including a local path."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Проверьте параметры запуска. Справка доступна через --help.\n")


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & 0x400
    )


def is_under(path, parent):
    return path == parent or parent in path.parents


def checked_root(raw):
    root = Path(os.path.abspath(os.path.expanduser(raw)))
    if str(root).startswith(("\\\\", "//")) or root == root.parent:
        raise UserError("Укажите отдельную папку или файл на локальном диске.")
    if os.name == "nt":
        from ctypes import windll

        if windll.kernel32.GetDriveTypeW(str(root.anchor)) not in {2, 3, 5, 6}:
            raise UserError("Укажите путь на локальном диске.")
    for path in (*reversed(root.parents), root):
        info = path.lstat()
        if is_link(info):
            raise UserError("Укажите прямой путь без символических ссылок.")
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise UserError("Укажите обычный файл или папку.")
    return root, info


def nested_mounts(root):
    if sys.platform != "linux":
        return set()
    mounts = {}
    with open("/proc/self/mountinfo", "rb") as source:
        for line in source:
            fields = line.rstrip(b"\n").split(b" ")
            raw_path = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[4])
            mounts[Path(os.fsdecode(raw_path))] = fields[fields.index(b"-", 6) + 1].decode("ascii")
    owner = next((path for path in (root, *root.parents) if path in mounts), None)
    if owner is None or mounts[owner] not in LOCAL_FILESYSTEMS:
        raise UserError("Выберите локальный том с поддерживаемой файловой системой.")
    return {path for path in mounts if path != root and is_under(path, root)}


def as_power_range(value):
    if value == 0:
        return [0, 1]
    lower = 1 << (value.bit_length() - 1)
    return [lower, lower * 2]


def bucket_for(value, cuts):
    for index, boundary in enumerate(cuts):
        if value < boundary:
            return index
    return len(cuts)


def histogram(counts, bounds, count_key, minimum=0):
    return [
        {
            "value_range": list(bounds[i:i + 2]),
            count_key: as_power_range(counts[i]) if counts[i] >= minimum else [0, minimum],
        }
        for i in range(len(bounds) - 1)
    ]


def share_range(amount, total):
    step = (amount * 4) // total if total else 0
    start = min(step, 3) * 25
    return [start, start + 25]


class Profile:
    def __init__(self):
        self.extension_counts = Counter()
        self.extension_bytes = Counter()
        self.sizes = Counter()
        self.directory_depths = Counter()
        self.links = False
        self.mounts = False
        self.special = False
        self.metadata_errors = False

    def add_file(self, name, size):
        suffix = os.path.splitext(name)[1][1:].casefold()
        extension = f".{suffix}" if suffix else "other_suffix"
        self.extension_counts[extension] += 1
        self.extension_bytes[extension] += size
        self.sizes[bucket_for(size, SIZE_CUTS)] += 1

    def summary(self):
        count = sum(self.extension_counts.values())
        total_bytes = sum(self.extension_bytes.values())
        extensions = {
            extension: {
                "files": as_power_range(entries),
                "logical_byte_share_percent": share_range(self.extension_bytes[extension], total_bytes),
            }
            for extension, entries in sorted(self.extension_counts.items())
        }
        if count < MIN_GROUP:
            return {"status": "below_reporting_threshold", "extensions": extensions}
        return {
            "status": "available",
            "regular_file_entries": as_power_range(count),
            "logical_bytes": as_power_range(total_bytes),
            "subdirectories": as_power_range(sum(self.directory_depths.values())),
            "directory_depth_distribution": histogram(
                self.directory_depths, (1, *DEPTH_CUTS, None), "directories"
            ),
            "file_size_distribution_bytes": histogram(
                self.sizes, (0, *SIZE_CUTS, None), "files", minimum=MIN_GROUP
            ),
            "extensions": extensions,
        }


@contextmanager
def open_directory(path, expected, parent_fd=None):
    fd = None
    try:
        if sys.platform == "linux":
            target = path.name if parent_fd is not None else path
            fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            actual = os.fstat(fd)
        else:
            actual = path.lstat()
        if is_link(actual) or not os.path.samestat(expected, actual):
            raise OSError("directory changed")
        with os.scandir(fd if fd is not None else path) as entries:
            yield entries, fd
    finally:
        if fd is not None:
            os.close(fd)


def scan(root, root_info, mounts):
    profile = Profile()
    if stat.S_ISREG(root_info.st_mode):
        profile.add_file(root.name, root_info.st_size)
        return profile

    stack = []

    def descend(path, info, parent_fd=None):
        context = open_directory(path, info, parent_fd)
        entries, fd = context.__enter__()
        stack.append((path, context, entries, fd))

    descend(root, root_info)
    try:
        while stack:
            directory, context, entries, fd = stack[-1]
            try:
                entry = next(entries)
            except StopIteration:
                stack.pop()
                context.__exit__(None, None, None)
                continue
            except OSError:
                profile.metadata_errors = True
                stack.pop()
                context.__exit__(None, None, None)
                continue
            path = directory / entry.name
            if path in mounts:
                profile.mounts = True
                continue
            try:
                if fd is not None:
                    info = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                else:
                    info = path.lstat()
                if is_link(info):
                    profile.links = True
                elif info.st_dev != root_info.st_dev:
                    profile.mounts = True
                elif stat.S_ISDIR(info.st_mode):
                    profile.directory_depths[bucket_for(len(stack), DEPTH_CUTS)] += 1
                    descend(path, info, fd)
                elif stat.S_ISREG(info.st_mode):
                    profile.add_file(entry.name, info.st_size)
                else:
                    profile.special = True
            except OSError:
                profile.metadata_errors = True
    finally:
        for _, context, _, _ in reversed(stack):
            context.__exit__(None, None, None)
    return profile


def write_report(output, report):
    payload = json.dumps(report, ensure_ascii=True, indent=2) + "\n"
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii", newline="\n") as stream:
            stream.write(payload)
    except (OSError, KeyboardInterrupt):
        output.unlink(missing_ok=True)
        raise


def checked_output(path, root):
    try:
        folder = path.parent.resolve(strict=True)
        if not folder.is_dir():
            raise NotADirectoryError
    except (OSError, RuntimeError, ValueError) as error:
        raise UserError("Папка для отчёта недоступна. Укажите существующую папку через --output.") from error
    output = folder / path.name
    if is_under(output, root):
        raise UserError("Выберите файл отчёта вне обследуемой папки.")
    if os.path.lexists(output):
        raise UserError("Файл отчёта уже существует. Укажите новое имя через --output.")
    return output


def main():
    parser = Parser(description="Собрать обезличенный профиль файлов.")
    parser.add_argument("--root", help="путь к локальной папке или файлу")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().with_name("profile.json"),
                        help="новый файл результата (по умолчанию profile.json рядом с программой)")
    args = parser.parse_args()
    try:
        if sys.platform not in {"linux", "win32"}:
            raise UserError("Поддерживаются Linux и Windows.")
        raw = args.root
        if raw is None:
            raw = input("Путь к папке или файлу: ")
        if not raw:
            raise UserError("Требуется путь к папке или файлу.")
        try:
            root, info = checked_root(raw)
        except (FileNotFoundError, NotADirectoryError) as error:
            raise UserError("Исходный путь не найден. При вводе в приглашении укажите его без кавычек.") from error
        except (OSError, ValueError) as error:
            raise UserError("Не удалось получить доступ к исходному пути. Проверьте путь и права на каталоги.") from error
        output = checked_output(args.output, root)
        try:
            profile = scan(root, info, nested_mounts(root))
        except (OSError, ValueError) as error:
            raise UserError("Не удалось начать обход выбранной папки. Проверьте права на чтение и вход.") from error
        report = {
            "minimum_file_group": MIN_GROUP,
            "coverage": {
                "status": "partial" if profile.metadata_errors else "completed_within_scope",
                "links_or_reparse_points_skipped": profile.links,
                "nested_mounts_skipped": profile.mounts,
                "special_entries_skipped": profile.special,
            },
            "corpus": profile.summary(),
        }
        try:
            write_report(output, report)
        except (OSError, ValueError) as error:
            raise UserError(
                "Не удалось записать отчёт. Через --output укажите новое имя файла в доступной для записи папке."
            ) from error
        print("Отчёт сохранён. Перед передачей проверьте его содержимое.")
        if profile.metadata_errors:
            print("Обход частичный. Часть метаданных недоступна.", file=sys.stderr)
            return 3
        return 0
    except UserError as error:
        print(error, file=sys.stderr)
    except EOFError:
        print("Путь к папке или файлу не введён.", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nСбор прерван.", file=sys.stderr)
        return 130
    return 2


if __name__ == "__main__":
    sys.exit(main())
