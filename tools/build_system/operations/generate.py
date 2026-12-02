"""
Implementation of the "generate" command.
"""

import argparse
import json
import logging
import subprocess
from pathlib import Path

import splat.scripts.split as splat_split
import splat.segtypes.common as splat_segtypes
from splat.segtypes.linker_entry import LinkerEntry

from build_system import ninja_syntax
from build_system.aspsx import get_aspsx
from build_system.env import Environment
from .clean import clean
from .split import split

LOG = logging.getLogger(__name__)


def add_subparser(subparsers):
    """
    Add the argument parser for the command to the action object for
    the main parser.
    """
    parser: argparse.ArgumentParser = subparsers.add_parser(
        "generate",
        help="Generates the Ninja build script for the project.",
        description="Generates the Ninja build script for the project.",
    )
    parser.add_argument(
        "--aspsx",
        help="Assemble C code with `aspsx` instead of `maspsx`.",
        action="store_true",
    )
    parser.set_defaults(func=_generate_cli)


def _generate_cli(env: Environment, args):
    """
    Handle the "generate" command of the CLI.
    """
    generate(env, use_aspsx=args.aspsx)
    LOG.info("Done generating build script.")
    LOG.info("")
    LOG.info("Use `ninja` at the root of the repository to build the project.")


def _generate_ninja_script(
    env: Environment, split_config: dict, linker_entries: list[LinkerEntry],
    aspsx: Path | None
):
    """
    Generate the Ninja build script.
    """

    # Regardless of flags, remove any existing build script.
    env.files.build_script.unlink(missing_ok=True)

    LOG.debug("C Compiler Command:    %s", env.generate_c_compiler_cmd("$tmp_dir", "$out.rsp"))
    LOG.debug("AS Command:            %s", env.generate_assembler_cmd())
    LOG.debug("LD Command:            %s", env.generate_linker_cmd())

    objdiff_units: list[dict] = []
    objdiff_categories: set[str] = set()

    with env.files.build_script.open("w") as f:
        ninja = ninja_syntax.Writer(f)

        # Declare a global variable used in certain rules for extra flags.
        ninja.variable("extra_flags", None)

        # Create rules for ninja build steps.
        ninja.rule(
            name="cpp",
            description="CPP          $in",
            command=f"{env.generate_c_preprocessor_cmd()} -MT $out -MF $out.d $in -o $out",
            depfile="$out.d",
            deps="gcc",
        )
        ninja.rule(
            name="cc",
            description="CC          $in",
            command=env.generate_c_compiler_cmd('$tmp_dir', '$out.rsp'),
            rspfile="$out.rsp",
            rspfile_content=env.generate_c_compiler_args("$in", "$out"),
        )
        ninja.rule(
            name="maspsx",
            description="MASPSX    $in",
            command=f"{env.generate_maspsx_cmd("$in", "$out")}",
        )
        if aspsx is not None:
            ninja.rule(
                name="aspsx",
                description="ASPSX       $in",
                command=env.generate_aspsx_cmd(aspsx, "$in", "$out"),
            )
        ninja.rule(
            name="as",
            description="ASSEMBLE    $in",
            # Force G0 for all raw ASM invocations.
            command=f"{env.generate_assembler_cmd()} -G0 $in -o $out",
        )
        ninja.rule(
            name="ld",
            description="LINK        $in",
            command=f"{env.generate_linker_cmd()} -T $in -o $out",
        )
        ninja.rule(
            name="rom",
            description="ROM         $in",
            command=f"{env.generate_objcopy_rom_cmd('0x95000')} $in $out",
        )
        ninja.rule(
            name="check",
            description="CHECK       $in",
            command="uv run configure.py check --binary $in --output $out",
        )
        ninja.rule(
            name="progress",
            description="PROGRESS    $in",
            command=f"{env.files.objdiff_cli} report generate -o {env.files.progress_report} -f json-pretty",
        )

        # The environment uses absolute paths, but we want to use relative paths
        # for the Ninja script. This is to allow `asm-differ` to auto-build
        # the binary after any source changes.
        local_final_elf = env.files.final_elf.relative_to(env.directories.root)
        local_final_rom = env.files.final_rom.relative_to(env.directories.root)
        local_ldscript = env.files.ldscript.relative_to(env.directories.root)
        local_ldmap = env.files.ldmap.relative_to(env.directories.root)
        local_build_dir = env.directories.build.relative_to(env.directories.root)

        linked_objects: set[Path] = set()
        # Add each object to the build script according to its segment type.
        for entry in linker_entries:
            segment = entry.segment

            # Any uncategorized TUs are likely data-only.
            cat_split = segment.name.split("/")
            category: str = cat_split[0] if len(cat_split) > 1 else "data"
            objdiff_categories.add(category)

            # Create the `objdiff` unit for this object.
            unit: dict = {}
            unit["name"] = segment.name
            unit["target_path"] = str(entry.object_path)
            unit["base_path"] = None
            unit["metadata"] = {}
            unit["metadata"]["progress_categories"] = [category]

            if _is_assemblable(segment):
                # Incomplete TU with no decompiled equivalent.
                _add_build_rule(ninja, entry.object_path, "as", entry.src_paths)
            else:
                # In-progress or fully decompiled TU which can be compared with the original.
                #
                # We have to run multiple intermediate steps to compile a file, so save those
                # intermediate steps on disk in a directory named after the target object.
                root_obj_dir = entry.object_path.with_suffix('')
                root_name = Path(entry.object_path.stem)
                cpp_out = root_obj_dir / root_name.with_suffix('.pp')
                cc1_out = root_obj_dir / root_name.with_suffix('.cc1')

                # Add the build steps to compile this module.
                g_flag = env.toolchain.get_g_level(entry.segment.name)
                extra_flags = env.toolchain.get_extra_flags(entry.segment.name)
                _add_build_rule(ninja, cpp_out, "cpp", entry.src_paths)
                if _is_c_code(segment):
                    # The DOS compiler only accepts 8.3 paths. Its temporary directory is
                    # this TU's build directory, which ninja creates for the output.
                    tmp_dir = root_obj_dir
                    if not all(_is_dos_name(part) for part in tmp_dir.parts):
                        raise ValueError(
                            f"C TU `{segment.name}` must use a DOS 8.3 file name "
                            f"(build path `{tmp_dir}`)"
                        )
                    _add_build_rule(
                        ninja, cc1_out, "cc", [cpp_out], [g_flag, *extra_flags],
                        {"tmp_dir": str(tmp_dir)}
                    )
                else:
                    raise AssertionError(f"Unknown segment type {type(segment)}!")
                if aspsx is not None:
                    aspsx_out = root_obj_dir / root_name.with_suffix('.s')
                    _add_build_rule(ninja, aspsx_out, "aspsx", [cc1_out], [g_flag])
                    _add_build_rule(ninja, entry.object_path, "as", [aspsx_out])
                else:
                    _add_build_rule(ninja, entry.object_path, "maspsx", [cc1_out], [g_flag])

                # We also want to build the original (now-unused) assembly file
                # so we can compare our decompiled result using `objdiff`.
                local_asm_out_path = segment.asm_out_path().relative_to(
                    env.directories.root
                )
                local_out_path = segment.out_path().relative_to(env.directories.root)
                target_path = (local_build_dir / local_asm_out_path).with_suffix(".s.o")
                _add_build_rule(ninja, target_path, "as", [local_asm_out_path])

                unit["target_path"] = str(target_path)
                unit["base_path"] = str(entry.object_path)
                unit["metadata"]["source_path"] = str(local_out_path)

            if entry.object_path.suffix == ".o":
                linked_objects.add(entry.object_path)

            objdiff_units.append(unit)

        # Add the linker step.
        ninja.build(
            outputs=[str(local_final_elf)],
            rule="ld",
            inputs=[str(local_ldscript)],
            implicit=[str(obj) for obj in linked_objects],
            implicit_outputs=[str(local_ldmap)],
        )

        # Add the final object step.
        ninja.build(
            outputs=[str(local_final_rom)],
            rule="rom",
            inputs=[str(local_final_elf)],
        )

        # Add a step to ensure the new binary matches.
        ninja.build(
            outputs=[str(local_build_dir / "build.sha1")],
            rule="check",
            inputs=[str(local_final_rom)],
        )

        # Add a step to print binary progress if matching.
        ninja.build(
            outputs=[str(local_build_dir / "progress.txt")],
            rule="progress",
            inputs=[str(local_ldmap)],
            implicit=[str(local_build_dir / "build.sha1")],
        )

    # Complete our `objdiff` configuration.
    objdiff_config: dict = {
        "$schema": "https://raw.githubusercontent.com/encounter/objdiff/main/config.schema.json",
        "custom_make": "ninja",
        "custom_args": [],
        "build_target": True,
        "build_base": True,
        "watch_patterns": [],
        "units": objdiff_units,
        "progress_categories": [{"id": c, "name": c} for c in objdiff_categories],
    }
    with env.files.objdiff_config.open(mode="w") as f:
        json.dump(objdiff_config, f, indent=2)


def generate(env: Environment, clean_first: bool = True, use_aspsx: bool = False):
    """
    Generate the Ninja build script for the project.
    """
    aspsx = get_aspsx(env) if use_aspsx else None

    if clean_first:
        LOG.info("Cleaning build artifacts.")
        clean(env)

    # If we can't detect that we've previously split the binary, distclean the repo first
    # to make sure we're in a good state before trying to build.
    split(env, clean_first=not env.previously_split())

    # Retrieve the linker entries generated by `splat`.
    linker_entries: list[LinkerEntry] = [
        entry
        for entry in splat_split.linker_writer.entries
        if entry.segment.type[0] != "." and entry.object_path is not None
    ]

    _generate_ninja_script(env, splat_split.config, linker_entries, aspsx)

    # While we're at it, just generate the `compile_commands.json` too so
    # IDEs can see our environment properly.
    LOG.info("Generating `compile_commands.json` for IDEs.")
    res = subprocess.run(["ninja", "-t", "compdb"], stdout=subprocess.PIPE, check=True)
    target = env.directories.root / "compile_commands.json"
    target.write_text(res.stdout.decode("utf-8"))


def _add_build_rule(
    ninja: ninja_syntax.Writer, output: Path, rule: str, inputs: list[Path],
    extra_flags: list[str] | None = None, variables: dict[str, str] | None = None
):
    """
    Add a build with the given output and inputs to the Ninja script.
    """
    extra_vars = dict(variables or {})
    if extra_flags:
        extra_vars["extra_flags"] = " ".join(extra_flags)

    ninja.build(
        outputs=[str(output)],
        rule=rule,
        inputs=[str(p) for p in inputs],
        variables=extra_vars
    )


def _is_dos_name(name: str) -> bool:
    """
    Determine if a single path component is a valid DOS 8.3 name.
    """
    stem, _, ext = name.partition(".")
    return 0 < len(stem) <= 8 and len(ext) <= 3 and "." not in ext


def _is_assemblable(segment: splat_segtypes.segment.Segment) -> bool:
    """
    Determine if the `splat` segment should be fed to the assembler directly.
    """
    assemblable_types = (
        splat_segtypes.asm.CommonSegAsm,
        splat_segtypes.data.CommonSegData,
        splat_segtypes.databin.CommonSegDatabin,
        splat_segtypes.rodatabin.CommonSegRodatabin,
    )
    return isinstance(segment, assemblable_types)


def _is_c_code(segment: splat_segtypes.segment.Segment) -> bool:
    """
    Determine if the `splat` segment should be fed to the C compiler.
    """
    return isinstance(segment, splat_segtypes.c.CommonSegC) and not isinstance(
        segment, splat_segtypes.cpp.CommonSegCpp
    )

