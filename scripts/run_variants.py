#!/usr/bin/env python3
"""Replay FUZNET inputs through Vivado parameter variants."""
import argparse
from collections import Counter
import csv
import fcntl
import hashlib
from itertools import chain, islice
import json
import math
import os
from pathlib import Path
import random
import secrets
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
STAGES = ('logic', 'power_pre', 'place', 'physical_pre', 'power_post', 'route', 'physical_post')
LOGIC_DEFAULT = ['-retarget', '-propconst', '-sweep', '-bufg_opt', '-shift_register_opt']
# Explicit opt_design switches accepted on Artix-7 by the 2026.2 probes.
# Architecture-specific switches (-mbufg_opt, -control_set_opt) and the
# property-only selector are intentionally absent; see the pool audit.
LOGIC_EXTRA = ['-muxf_remap', '-carry_remap', '-control_set_merge',
               '-merge_equivalent_drivers', '-remap', '-aggressive_remap',
               '-resynth_remap', '-resynth_area', '-resynth_seq_area',
               '-dsp_register_opt', '-bram_power_opt', '-memory_opt',
               '-srl_remap_modes {{min_depth_ffs_to_srl 4}}',
               '-srl_remap_modes {{max_depth_srl_to_ffs 4}}',
               '-srl_remap_modes {{target_ff_util 20 target_lutram_util 50}}',
               '-hier_fanout_limit 512', '-hier_fanout_limit 1024']
PHYSICAL_PRE_DEFAULT = ['-fanout_opt', '-placement_opt', '-restruct_opt', '-critical_cell_opt']
PHYSICAL_POST_DEFAULT = ['-placement_opt', '-routing_opt', '-restruct_opt', '-critical_cell_opt']
PHYSICAL_PRE = PHYSICAL_PRE_DEFAULT + [
    '-dsp_register_opt', '-bram_register_opt', '-bram_enable_opt',
    '-shift_register_opt', '-critical_pin_opt', '-hold_fix',
    '-aggressive_hold_fix', '-insert_negative_edge_ffs', '-retime']
# BRAM/DSP register and SRL options are rejected by this build in the
# post-route state ("not supported yet for post-route physical synthesis").
PHYSICAL_POST = PHYSICAL_POST_DEFAULT + [
    '-clock_opt', '-critical_pin_opt', '-hold_fix', '-aggressive_hold_fix',
    '-insert_negative_edge_ffs', '-retime']
PHYSICAL_PRE_EXTRA = PHYSICAL_PRE[len(PHYSICAL_PRE_DEFAULT):]
PHYSICAL_POST_EXTRA = PHYSICAL_POST[len(PHYSICAL_POST_DEFAULT):]
SPLIT_LOGIC_DEFAULT = LOGIC_DEFAULT + ['-bram_power_opt']
SPLIT_PHYSICAL_PRE_DEFAULT = PHYSICAL_PRE_DEFAULT + ['-dsp_register_opt', '-bram_register_opt', '-fanout_opt']
PLACE = ['place_design', 'place_design -directive Quick',
         'place_design -no_psip', 'place_design -no_bufg_opt',
         'place_design -no_timing_driven',
         'place_design -no_psip -no_bufg_opt',
         'place_design -no_bufg_opt -no_timing_driven',
         'place_design -no_timing_driven -no_psip',
         'place_design -no_psip -no_bufg_opt -no_timing_driven',
         'place_design -clock_vtree_type balanced',
         'place_design -clock_vtree_type intraSLR',
         'place_design -clock_vtree_type interSLR',
         'place_design -net_delay_weight low',
         'place_design -net_delay_weight medium',
         'place_design -net_delay_weight high',
         'place_design -directive Default -no_psip -no_bufg_opt',
         'place_design -directive Quick -no_psip -no_bufg_opt']
ROUTE = ['route_design', 'route_design -directive Quick',
         'route_design -no_psir', 'route_design -tns_cleanup',
         'route_design -no_timing_driven',
         'route_design -no_timing_driven -no_psir',
         'route_design -tns_cleanup -no_psir',
         'route_design -preserve',
         'route_design -preserve -tns_cleanup',
         'route_design -directive Default -tns_cleanup',
         'route_design -directive Quick -tns_cleanup']
POWER_SCOPES = ('all', 'reg', 'srl', 'bram', 'reg srl', 'none')
STOP = False
ACTIVE = None
WORKERS = []


def wait_for_resources(args, output):
    while not STOP:
        available = int(re.search(r'MemAvailable:\s+(\d+)', Path('/proc/meminfo').read_text())[1]) / 1024**2
        disk = shutil.disk_usage(output).free / 1024**3
        if available >= args.min_memory_gib and disk >= args.min_disk_gib:
            return True
        if not args.continuous:
            raise RuntimeError('memory or disk reserve reached; rerun the same command to resume')
        print(f'Waiting for resources: available RAM {available:.1f} GiB, disk {disk:.1f} GiB', flush=True)
        time.sleep(5)
    return False


def write_json(path, data):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n')
    temporary.replace(path)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tcl_string(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$').replace('[', '\\[').replace('\n', '\\n') + '"'


def normalized(path):
    source = '\n'.join(line for line in path.read_text().splitlines()
                       if not line.lstrip().startswith('//'))
    return ' '.join(re.sub(r'\(\*.*?\*\)', '', source, flags=re.S).split())


def classify_failure(vivado, log):
    """Classify implementation failures so the v2 feedback can react per kind."""
    code = vivado.get('returncode')
    if code in (134, 139) or 'Abnormal program termination' in log:
        return 'tool_crash'
    if vivado.get('state') == 'timeout':
        return 'timeout'
    # Successful Vivado logs echo the generated Tcl checks, including the
    # literal "incomplete or erroneous routing" string. Only classify a real
    # implementation failure when Vivado itself returned nonzero.
    if code in (0, None):
        return None
    if 'incomplete or erroneous routing' in log and 'while executing' in log:
        return 'routing_incomplete'
    return 'tool_error'


def mismatch_signature(folder):
    """Return (cycle, triggered wires) from the Verilator replay log, if any."""
    log = folder / 'logs' / 'verilator_run.log'
    if not log.exists():
        return None
    text = log.read_text()
    cycle = re.search(r'^\[TB\] Triggered at cycle (\d+)', text, re.M)
    wires = tuple(re.findall(r'^\[TB\] Triggered by wire (\S+)', text, re.M))
    if cycle is None or not wires:
        return None
    return (int(cycle.group(1)), wires)


def command_version(executable):
    result = subprocess.run([executable, '-version'], capture_output=True, text=True, timeout=30)
    lines = (result.stdout + result.stderr).strip().splitlines()
    if result.returncode or not lines:
        raise ValueError(f'{executable}: unable to read version')
    return lines[0]


def verification_tools():
    result = {}
    for name, option in [('yosys', '-V'), ('verilator', '--version'),
                         ('make', '--version'), ('g++', '--version')]:
        path = shutil.which(name)
        version = subprocess.run([path, option], capture_output=True, text=True,
                                 timeout=30, check=True)
        result[name] = {'path': path, 'version': version.stdout.splitlines()[0]}
    return result


def artifact_hashes(folder):
    files = [folder / name for name in ('sequence.json', 'plan.json', 'feedback.json', 'impl.tcl', 'fuzzed_netlist.v',
             'cell_sim.v', 'synth.v', 'impl.v', 'final.dcp', 'route_status.txt',
             'stage_runtimes.csv', 'verify.sh', 'struct_check.ys', 'miter.ys',
             'eq_top.v', 'eq_top_tb.cpp') if (folder / name).is_file()]
    for directory in ('stages', 'logs'):
        files.extend(path for path in (folder / directory).glob('*') if path.is_file())
    return {str(path.relative_to(folder)): digest(path) for path in sorted(files)}


def terminate(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    except ProcessLookupError:
        process.wait()
    finally:
        # A terminated shell can leave descendants that ignore SIGTERM.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def interrupt(_signum, _frame):
    global STOP
    STOP = True
    for worker in WORKERS:
        if worker.poll() is None:
            worker.send_signal(signal.SIGTERM)
    if ACTIVE is not None and ACTIVE.poll() is None:
        terminate(ACTIVE)


def execute(command, cwd, log, timeout, env=None):
    global ACTIVE
    if STOP:
        log.write_text('Interrupted before process startup\n')
        return {'state': 'interrupted', 'returncode': None, 'seconds': 0}
    started = time.monotonic()
    with log.open('w') as output:
        ACTIVE = subprocess.Popen(command, cwd=cwd, stdout=output, stderr=subprocess.STDOUT,
                                  start_new_session=True, env=env)
        if STOP:
            terminate(ACTIVE)
        state = 'finished'
        try:
            code = ACTIVE.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            terminate(ACTIVE)
            code = ACTIVE.returncode
            state = 'timeout'
        finally:
            ACTIVE = None
    if STOP:
        state = 'interrupted'
    return {'state': state, 'returncode': code, 'seconds': round(time.monotonic() - started, 3)}


def metadata(case, args):
    data = json.loads((case / 'case.json').read_text()) if (case / 'case.json').exists() else {}
    journal = case / 'logs/vivado.jou'
    if journal.exists():
        match = re.search(r'^# Command line\s*:\s*(.*)$', journal.read_text(), re.M)
        if match:
            words = shlex.split(match[1])
            if '-tclargs' in words:
                values = words[words.index('-tclargs') + 1:]
                if len(values) >= 6:
                    data.setdefault('top', values[3])
                    data.setdefault('clock_period', float(values[5]))
    if 'seed' not in data:
        match = re.search(r'0x[0-9a-fA-F]{8}', case.name)
        if not match:
            raise ValueError(f'{case}: seed missing from case.json and directory name')
        data['seed'] = match[0]
    data['seed'] = str(int(str(data['seed']), 0))
    if 'top' not in data:
        raise ValueError(f'{case}: top missing from case.json and logs/vivado.jou')
    data['clock_period'] = float(data.get('clock_period', args.clock_period))
    if not math.isfinite(data['clock_period']) or data['clock_period'] <= 0:
        raise ValueError(f'{case}: invalid clock period')
    data['part'] = args.part
    source_tcl = case / 'impl.tcl'
    if source_tcl.exists():
        match = re.search(r'^set part\s+(\S+)', source_tcl.read_text(), re.M)
        if match and match[1] != args.part:
            raise ValueError(f'{case}: saved device {match[1]} differs from --part {args.part}')
    return data


def power(scope):
    # Selections accumulate. Clear them before choosing an independent scope.
    return ['set_power_opt -cell_types none', f'set_power_opt -cell_types {{{scope}}}', 'power_opt_design']


def actions(command, selected):
    return [f'{command} {option}' for option in selected]


def plan_signature(stages):
    # Explicit Default and an omitted directive select the same base strategy.
    canonical = {stage: [command.replace(' -directive Default', '') for command in commands]
                 for stage, commands in stages.items()}
    return json.dumps(canonical)


def collect_feedback(folder, stages):
    """Compare consecutive saved states, preserving the meaning of each signal."""
    steps = []
    previous = 'input'
    index = 0
    for stage, commands in stages.items():
        for command in commands:
            index += 1
            label = f'{index:02d}_{stage}'
            before = folder / 'stages' / previous
            after = folder / 'stages' / label
            if not after.with_suffix('.v').exists():
                continue
            step = {'index': index, 'stage': stage, 'command': command,
                    'before': previous, 'after': label}
            for suffix, key in [('.v', 'functional_export_changed'),
                                ('.cells.tsv', 'cell_state_changed'),
                                ('.nets.tsv', 'net_routes_changed')]:
                left, right = before.with_suffix(suffix), after.with_suffix(suffix)
                if left.exists() and right.exists():
                    if suffix == '.nets.tsv':
                        routes = []
                        for path in (left, right):
                            with path.open() as handle:
                                routes.append({row['net']: row['route'] for row in
                                               csv.DictReader(handle, delimiter='\t')
                                               if row['route'].strip() not in ('', '{}')})
                        step[key] = routes[0] != routes[1]
                    else:
                        step[key] = normalized(left) != normalized(right) if suffix == '.v' else left.read_bytes() != right.read_bytes()
            timing = after.with_suffix('.timing.tsv')
            if timing.exists():
                with timing.open() as handle:
                    step['timing'] = dict(csv.reader(handle, delimiter='\t'))
            cells = after.with_suffix('.cells.tsv')
            if cells.exists():
                with cells.open() as handle:
                    rows = list(csv.DictReader(handle, delimiter='\t'))
                step['primitive_counts'] = dict(Counter(row['primitive'] for row in rows))
                step['physical_optimization_cells'] = sum(bool(row['optimizations']) for row in rows)
            steps.append(step)
            previous = label
    write_json(folder / 'feedback.json', {'steps': steps})
    return {
        'recorded_steps': len(steps),
        'changed_commands': [step['command'] for step in steps
                             if step.get('functional_export_changed')],
        **{key: sum(step.get(key, False) for step in steps)
           for key in ('functional_export_changed', 'cell_state_changed', 'net_routes_changed')}
    }


def sequence(kind, rng):
    if kind == 'original':
        return dict(zip(STAGES, [['opt_design'], ['power_opt_design'], ['place_design'],
                               ['phys_opt_design'], ['power_opt_design'], ['route_design'], ['phys_opt_design']]))
    if kind == 'explicit-default':
        return dict(zip(STAGES, [actions('opt_design', SPLIT_LOGIC_DEFAULT), power('all'), ['place_design'],
                               actions('phys_opt_design', SPLIT_PHYSICAL_PRE_DEFAULT), power('all'), ['route_design'],
                               actions('phys_opt_design', PHYSICAL_POST_DEFAULT)]))
    logic = [item for item in LOGIC_DEFAULT if rng.random() < .8]
    logic += rng.sample(LOGIC_EXTRA, rng.randint(1, 3))
    rng.shuffle(logic)
    before = [item for item in PHYSICAL_PRE_DEFAULT if rng.random() < .8]
    before += rng.sample(PHYSICAL_PRE_EXTRA, rng.randint(1, 2))
    after = [item for item in PHYSICAL_POST_DEFAULT if rng.random() < .8]
    after += rng.sample(PHYSICAL_POST_EXTRA, rng.randint(1, 2))
    rng.shuffle(before)
    rng.shuffle(after)
    route = [rng.choice(ROUTE)]
    if rng.random() < .75:
        route += rng.sample(['route_design', 'route_design -no_psir',
                             'route_design -tns_cleanup', 'route_design -preserve'], rng.randint(1, 2))
    return dict(zip(STAGES, [actions('opt_design', logic), power(rng.choice(['all', 'reg', 'srl', 'bram', 'reg srl', 'none'])),
                           [rng.choice(PLACE)], actions('phys_opt_design', before),
                           power(rng.choice(['all', 'reg', 'srl', 'bram', 'reg srl', 'none'])), route,
                           actions('phys_opt_design', after)]))


def skeleton_sequence(rng):
    """Sample individual switches and render them for the current design state."""
    branch = rng.random()
    if branch < .2:
        placement = 'place_design -clock_vtree_type ' + rng.choice(('balanced', 'intraSLR', 'interSLR'))
    elif branch < .4:
        placement = 'place_design -net_delay_weight ' + rng.choice(('low', 'medium', 'high'))
    else:
        place_options = [option for option in ('-no_psip', '-no_bufg_opt', '-no_timing_driven')
                         if rng.random() < .5]
        placement = ' '.join(['place_design', *place_options])

    def full_route():
        options = ['route_design']
        # A timing-driven cleanup has no purpose in the non-timing mode.
        timing = rng.choice((None, '-no_timing_driven', '-tns_cleanup'))
        if timing:
            options.append(timing)
        if rng.random() < .5:
            options.append('-no_psir')
        return ' '.join(options)

    def repair_route():
        # A post-route logic change can leave the previous routing invalid.
        # Repair it with a complete route that does not use -tns_cleanup;
        # the Tcl check between stages aborts if errors remain, and cleanup
        # can be sampled as a separate action only after that check passes.
        options = ['route_design']
        timing = rng.choice((None, '-no_timing_driven'))
        if timing:
            options.append(timing)
        if rng.random() < .5:
            options.append('-no_psir')
        return ' '.join(options)

    main_route = full_route()
    plan = {}
    counts = Counter()

    def append(stage, commands):
        counts[stage] += 1
        key = stage if counts[stage] == 1 else f'{stage}-{counts[stage]}'
        plan[key] = commands

    # Each entry is an individual switch or power scope. The Tcl command is
    # its host, so phase filtering happens before any option is sampled.
    late_logic = ('-retarget', '-propconst', '-sweep')
    linked = [('logic', [command]) for command in
              actions('opt_design', LOGIC_DEFAULT + LOGIC_EXTRA)]
    linked += [('power_pre', power(scope)) for scope in POWER_SCOPES]
    placed = [('logic_placed', [command]) for command in actions('opt_design', late_logic)]
    placed += [('power_post', power(scope)) for scope in POWER_SCOPES]
    placed += [('place_post', ['place_design -post_place_opt'])]
    placed += [('physical_pre', [command]) for command in actions('phys_opt_design', PHYSICAL_PRE)]
    routed = [('logic_routed', [command]) for command in actions('opt_design', late_logic)]
    routed += [('physical_post', [command]) for command in actions('phys_opt_design', PHYSICAL_POST)]
    routed += [('reroute', [command]) for command in
               actions('route_design', ('-no_psir', '-no_timing_driven', '-tns_cleanup', '-preserve'))]

    # Match the split control's action counts. Each power scope plus its
    # power_opt_design call counts as one action.
    phases = ((linked, len(SPLIT_LOGIC_DEFAULT) + 1, ('place', [placement])),
              (placed, len(SPLIT_PHYSICAL_PRE_DEFAULT) + 1, ('route', [main_route])),
              (routed, len(PHYSICAL_POST_DEFAULT), None))
    for choices, limit, anchor in phases:
        for _ in range(rng.randint(0, limit)):
            stage, commands = rng.choice(choices)
            append(stage, commands)
            if stage == 'logic_routed':
                # First repair the invalidated routing without cleanup.
                append('repair', [repair_route()])
                # Cleanup is a separate action only after the repair check.
                if rng.random() < .5:
                    cleanup = 'route_design -tns_cleanup'
                    if rng.random() < .5:
                        cleanup += ' -no_psir'
                    append('reroute_cleanup', [cleanup])
        if anchor:
            append(*anchor)
    return plan


def paired_plans(rng, budget, rows, root):
    controls = [(name, sequence(name, rng)) for name in ('original', 'explicit-default')]
    for name, plan in controls:
        yield name, plan, 'control', None
    seen = {method: {plan_signature(plan) for _, plan in controls}
            for method in ('independent_random', 'parent_mutation')}
    for number in range(1, budget + 1):
        for arm, method in enumerate(seen):
            name = f'variant-{2 * number - 1 + arm:03d}'
            for attempt in range(1000):
                plan = sequence('variant', rng)
                parent = None
                if arm and number > 1:
                    eligible = [r for r in rows if r.get('method') == method and r.get('export_hash')]
                    if eligible:
                        frequency = Counter(r['export_hash'] for r in eligible)
                        chosen = rng.choices(eligible, weights=[1 / frequency[r['export_hash']] for r in eligible])[0]
                        parent = chosen['name']
                        base = json.loads((root / parent / 'sequence.json').read_text())
                        stage = rng.choice(STAGES)
                        donor = plan[stage]
                        plan = base
                        commands = plan[stage]
                        if stage in ('place', 'power_pre', 'power_post'):
                            plan[stage] = donor
                        else:
                            operation = rng.choice(('insert', 'delete', 'swap', 'replace'))
                            pos = rng.randrange(len(commands))
                            if operation == 'insert' and len(commands) < (3 if stage == 'route' else 10):
                                commands.insert(pos + 1, rng.choice(donor))
                            elif operation == 'delete' and len(commands) > 1 and not (stage == 'route' and pos == 0):
                                commands.pop(pos)
                            elif operation == 'swap' and stage != 'route':
                                other = rng.randrange(len(commands))
                                commands[pos], commands[other] = commands[other], commands[pos]
                            else:
                                commands[pos] = donor[0] if stage == 'route' and pos == 0 else rng.choice(donor)
                signature = plan_signature(plan)
                if signature not in seen[method]:
                    seen[method].add(signature)
                    yield name, plan, method, parent
                    break
            else:
                raise RuntimeError('Could not generate a unique candidate')


def generate_tcl(stages, info, threads, *, skeleton=False):
    lines = [f'set_param general.maxThreads {threads}',
             'read_verilog fuzzed_netlist.v',
             f'link_design -part {tcl_string(info["part"])} -top {tcl_string(info["top"])}',
             'set output_ports [get_ports -quiet -filter {DIRECTION == OUT}]',
             'if {![llength $output_ports]} {error "input has no observable output ports"}',
             'set output_cells [all_fanin -flat -only_cells -to $output_ports]',
             'set active_cells [filter $output_cells {REF_NAME != IBUF && REF_NAME != OBUF && REF_NAME != BUFG && REF_NAME != GND && REF_NAME != VCC}]',
             'if {![llength $active_cells]} {error "output cones contain no internal logic cells"}',
             f'create_clock -name clk -period {info["clock_period"]} [get_ports clk]',
             'file mkdir stages', 'set timing [open stage_runtimes.csv w]',
             'puts $timing "index,stage,command,milliseconds"',
             'proc snapshot {name} {',
             '  write_verilog -force -mode funcsim stages/$name.v',
             '  write_checkpoint -force stages/$name.dcp',
             '  write_xdc -force stages/$name.xdc',
             '  report_route_status -file stages/$name.route.txt',
             '  set cells [open stages/$name.cells.tsv w]',
             '  puts $cells "cell\tprimitive\tlocation\tbel\toptimizations"',
             '  foreach cell [lsort [get_cells -hierarchical -quiet]] {',
             '    puts $cells [join [list $cell [get_property REF_NAME $cell] [get_property -quiet LOC $cell] [get_property -quiet BEL $cell] [get_property -quiet PHYS_OPT_MODIFIED $cell]] "\t"]',
             '  }', '  close $cells',
             '  set nets [open stages/$name.nets.tsv w]',
             '  puts $nets "net\troute"',
             '  foreach net [lsort [get_nets -hierarchical -quiet]] {',
             r'    regsub -all {\s+} [get_property -quiet ROUTE $net] { } route',
             '    puts $nets "$net\t$route"',
             '  }', '  close $nets',
             '  set timing_state [open stages/$name.timing.tsv w]',
             '  foreach {kind delay} {setup_wns max hold_wns min} {',
             '    set path [get_timing_paths -quiet -delay_type $delay -max_paths 1]',
             '    set slack unavailable',
             '    if {[llength $path]} {set slack [get_property SLACK $path]}',
             '    puts $timing_state "$kind\t$slack"',
             '  }', '  close $timing_state', '}',
             'write_verilog -force -mode funcsim -rename_top synth synth.v', 'snapshot input']
    index = 0
    check_placement = 'if {![report_route_status -boolean_check PLACED_FULLY]} {error "incomplete placement"}'
    check_routing = 'if {![report_route_status -boolean_check ROUTED_FULLY] || [report_route_status -boolean_check ERRORS_IN_ROUTES]} {error "incomplete or erroneous routing"}'
    for stage, commands in stages.items():
        kind = stage.split('-', 1)[0]
        for command in commands:
            index += 1
            label = f'{index:02d}_{stage}'
            lines.append(f'puts {tcl_string("STAGE_BEGIN " + label + " " + command)}')
            if skeleton and kind in ('route', 'reroute', 'repair', 'reroute_cleanup',
                                     'logic_placed', 'physical_pre', 'power_post', 'place_post'):
                lines.append(check_placement)
            if skeleton and kind in ('logic_routed', 'physical_post'):
                lines.append(check_routing)
            lines += ['set started [clock milliseconds]', command,
                      f'puts $timing [format {{%d,%s,%s,%d}} {index} {stage} {tcl_string(command)} [expr {{[clock milliseconds]-$started}}]]',
                      'flush $timing', f'snapshot {label}', f'puts "STAGE_DONE {label}"']
            if command == 'power_opt_design':
                lines.append(f'report_power_opt -file stages/{label}.power.txt')
        if kind == 'physical_post' and skeleton:
            # A post-route physical optimization can leave routing errors.
            # Repair with a complete route that does not use -tns_cleanup.
            lines += [
                'if {![report_route_status -boolean_check ROUTED_FULLY] || [report_route_status -boolean_check ERRORS_IN_ROUTES]} {',
                '  route_design -no_timing_driven -no_psir',
                '  if {![report_route_status -boolean_check ROUTED_FULLY] || [report_route_status -boolean_check ERRORS_IN_ROUTES]} {error "physical repair failed"}',
                f'  snapshot {label}_repair',
                '}',
            ]
        if kind in ('route', 'reroute', 'repair', 'reroute_cleanup') or (kind == 'physical_post' and not skeleton):
            lines.append(check_routing)
        if kind == 'place':
            lines.append(check_placement)
    if skeleton:
        lines.append(check_routing)
    lines += ['close $timing', 'report_route_status -file route_status.txt',
              'write_verilog -force -mode funcsim -rename_top impl impl.v',
              'write_checkpoint -force final.dcp', 'puts "VARIANT_COMPLETE"', 'exit 0']
    return '\n'.join(lines) + '\n'


def verify(folder, info, args):
    for name in ('miter.log', 'verilator_run.log'):
        stale = folder / 'logs' / name
        if stale.exists():
            stale.unlink()
    env = os.environ.copy()
    env.update(SEED=info['seed'], PRIMS_V=str(folder / 'cell_sim.v'), TOP=info['top'])
    bram = any(
        re.search(r'(?m)^\s*RAMB(?:18|36)E1\b', (folder / name).read_text())
        for name in ('synth.v', 'impl.v')
        if (folder / name).exists()
    )
    common = ['set -uo pipefail', f'cd {shlex.quote(str(ROOT))}',
              'source flows/fuzzing/lib.sh', 'source flows/fuzzing/50_verilator.sh',
              f'out={shlex.quote(str(folder))}']
    if bram:
        # The compact RAMB model lets Verilator exercise BRAM data.  The
        # structural/miter paths would otherwise flatten the 1024-word memory
        # into SAT clauses and can take minutes per variant.
        script = '\n'.join(common + [
            'set +e',
            'run_verilator "$out" synth impl "$out/logs"; simulation=$?',
            'echo "VERIFY_SIMULATION=$simulation"', 'exit 0'])
    else:
        script = '\n'.join(common + [
            'source flows/fuzzing/30_struct.sh',
            'source flows/fuzzing/40_miter.sh',
            'run_struct "$out" synth impl "$out/logs"; struct=$?',
            'echo "VERIFY_STRUCT=$struct"',
            'if (( struct == 0 )); then exit 0; fi',
            'run_miter "$out" synth impl "$out/logs"; miter=$?',
            'echo "VERIFY_MITER=$miter"',
            'if (( miter == 0 )); then exit 0; fi',
            # Unknown and timeout also reach simulation.
            'run_verilator "$out" synth impl "$out/logs"; simulation=$?',
            'echo "VERIFY_SIMULATION=$simulation"', 'exit 0'])
        # lib.sh enables errexit. Disable it again before running expected failing stages.
        script = script.replace('run_struct "$out"', 'set +e\nrun_struct "$out"', 1)
    (folder / 'verify.sh').write_text(script + '\n')
    execution = execute(['bash', 'verify.sh'], folder, folder / 'logs/verification.log', args.verify_timeout, env)
    output = (folder / 'logs/verification.log').read_text()
    tokens = dict(re.findall(r'^VERIFY_(\w+)=(\d+)$', output, re.M))
    result = {'execution': execution, 'codes': tokens, 'bram': bram}
    simulation_log = folder / 'logs/verilator_run.log'
    simulation_output = simulation_log.read_text() if simulation_log.exists() else ''
    simulation_mismatch = bool(re.search(r'^\[TB\] Triggered at cycle \d+', simulation_output, re.M))
    if execution['state'] == 'interrupted':
        result['status'] = 'verification_interrupted'
    elif tokens.get('MITER') == '1':
        result['status'] = 'miter_counterexample_candidate'
    elif execution['state'] != 'finished':
        result['status'] = 'verification_' + execution['state']
    elif execution['returncode'] != 0:
        result['status'] = 'verification_error'
    elif tokens.get('STRUCT') == '0':
        result['status'] = 'structural_pass'
    elif tokens.get('MITER') == '0':
        result['status'] = 'miter_pass'
    elif tokens.get('SIMULATION') == '1' and simulation_mismatch:
        result['status'] = 'counterexample_candidate'
    elif tokens.get('SIMULATION') == '0':
        result['status'] = 'simulation_pass'
    else:
        result['status'] = 'verification_error'
    return result


def probe_pre_action(case, action, info, args):
    """Run one pre-place action alone on the original input and verify it."""
    slug = hashlib.sha256(action.key.encode()).hexdigest()[:12]
    probe = case / 'probes' / slug
    cache = probe / 'probe.json'
    if cache.exists():
        return json.loads(cache.read_text())
    probe.mkdir(parents=True, exist_ok=True)
    (probe / 'logs').mkdir(exist_ok=True)
    for name in ('fuzzed_netlist.v', 'cell_sim.v'):
        source = case / name
        if source.exists():
            shutil.copy2(source, probe / name)
    tcl = [
        f'set_param general.maxThreads {args.threads}',
        'read_verilog fuzzed_netlist.v',
        f'link_design -part {tcl_string(info["part"])} -top {tcl_string(info["top"])}',
        f'create_clock -name clk -period {info["clock_period"]} [get_ports clk]',
        'write_verilog -force -mode funcsim -rename_top synth synth.v',
        *action.commands,
        'write_verilog -force -mode funcsim -rename_top impl impl.v',
        'exit 0',
    ]
    (probe / 'probe.tcl').write_text('\n'.join(tcl) + '\n')
    vivado = execute([args.vivado_bin, '-mode', 'batch', '-log', 'logs/vivado.log',
                      '-journal', 'logs/vivado.jou', '-source', 'probe.tcl'],
                     probe, probe / 'logs/console.log', args.timeout)
    result = {'action': action.key, 'commands': list(action.commands), 'vivado': vivado}
    if (probe / 'synth.v').exists() and (probe / 'impl.v').exists():
        result['verification'] = verify(probe, info, args)
        result['mismatch'] = mismatch_signature(probe)
    write_json(cache, result)
    return result


def classify_root_cause(case, plan, info, args, mismatch, generator):
    """Probe pre-place feature actions; return the one reproducing the same mismatch."""
    if not mismatch:
        return None
    candidates = [action for action in plan.pre
                  if action.key.startswith('pre:opt_design ')
                  and action.key in generator.coverage.tier0_keys
                  and len(action.commands) == 1]
    candidates.sort(key=lambda action: action.key not in generator.policy.must)
    for action in candidates[:4]:
        probe = probe_pre_action(case, action, info, args)
        probe_mismatch = probe.get('mismatch')
        if probe_mismatch is None:
            continue
        probe_mismatch = (probe_mismatch[0], tuple(probe_mismatch[1]))
        if probe_mismatch == tuple(mismatch):
            return action.key
    return None


def compare_original_vs_random(folder, baseline, info, args):
    """Run the existing output-vector comparator for one O/V pair."""
    if not baseline.is_file() or not (folder / 'impl.v').is_file():
        return {'ov_status': 'ov_missing_netlist', 'ov_error': 'missing impl.v or baseline'}
    try:
        seed = int(str(info.get('seed', args.seed)), 0)
    except (TypeError, ValueError):
        seed = int(args.seed)
    workdir = folder / 'ov-compare'
    log_path = folder / 'logs' / 'ov_compare.log'
    cmd = [
        sys.executable, str(ROOT / 'scripts/compare_outputs.py'),
        '--gold', str(baseline),
        '--gate', str(folder / 'impl.v'),
        '--cell-sim', str(folder / 'cell_sim.v'),
        '--seed', str(seed),
        '--cycles', str(args.ov_cycles),
        '--workdir', str(workdir),
        '--timeout', str(int(args.ov_timeout)),
    ]
    try:
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                              timeout=args.ov_timeout + 30)
        log_path.write_text(proc.stdout + proc.stderr)
        result_path = workdir / 'result.json'
        data = json.loads(result_path.read_text()) if result_path.is_file() else {}
        if proc.returncode == 0:
            status = 'ov_same'
        elif proc.returncode == 1:
            status = 'ov_mismatch'
        else:
            status = 'ov_error'
        return {
            'ov_status': status,
            'ov_returncode': proc.returncode,
            'ov_workdir': str(workdir),
            'ov': {
                'same': data.get('same'),
                'first_mismatch': data.get('first_mismatch'),
                'mismatch_cycles': data.get('mismatch_cycles'),
                'cycles': data.get('cycles'),
                'output_bits': data.get('output_bits'),
            } if data else None,
        }
    except Exception as exc:
        log_path.write_text(f'{type(exc).__name__}: {exc}\n')
        return {'ov_status': 'ov_error', 'ov_error': f'{type(exc).__name__}: {exc}'}


def run_case(case, args, version, tools, *, candidate_limit=None):
    info = metadata(case, args)
    output = case / 'variants' / args.run_name
    output.mkdir(parents=True, exist_ok=True)
    source = case / 'fuzzed_netlist.v'
    model = case / 'cell_sim.v'
    if not model.exists():
        model = ROOT / 'hardware/xilinx/cell_sim.v'
    provenance = {'case': str(case), 'metadata': info, 'vivado_version': version,
                  'controls': {'original': 'Original full-command flow',
                               'explicit-default': 'Split-call control; equivalence to the original is measured'},
                  'paired_search': args.paired_search, 'sequence_mode': args.sequence_mode,
                  'sequence_seed': args.seed, 'variants': args.variants,
                  'threads': args.threads, 'vivado_timeout': args.timeout,
                  'verification_timeout': args.verify_timeout,
                  'source_sha256': digest(source), 'model_sha256': digest(model),
                  'model_source': str(model), 'runner_sha256': digest(Path(__file__)),
                  'verification_tools': tools,
                  'verification_sources': {str(path.relative_to(ROOT)): digest(path) for path in
                    [ROOT / 'scripts/gen_miter.py', *sorted((ROOT / 'flows/fuzzing').glob('*.sh')),
                     *sorted((ROOT / 'flows/yosys').glob('*.in'))]}}
    if args.sequence_mode == 'skeleton-random-v2':
        provenance['algorithm_v2'] = {
            'generator_sha256': digest(ROOT / 'prototype/algo_v2/generator.py'),
            'similarity_threshold': 0.90,
            'length_sigma_factor': 0.75,
        }
    manifest = output / 'manifest.json'
    if manifest.exists() and json.loads(manifest.read_text()) != provenance:
        raise ValueError(f'{output}: different input or configuration; choose a new --run-name')
    write_json(manifest, provenance)
    rng = random.Random(f'{args.seed}:{info["seed"]}:{digest(source)}')
    plans = [('original', sequence('original', rng)), ('explicit-default', sequence('explicit-default', rng))]
    seen = {plan_signature(plan) for _, plan in plans}
    skeleton = args.sequence_mode in ('skeleton-random', 'skeleton-random-v2', 'random-plan')
    v2_generator = None
    v2_plans = {}
    v2_info = {}
    if args.sequence_mode == 'skeleton-random-v2':
        sys.path.insert(0, str(ROOT))
        from prototype.algo_v2.generator import CampaignState, Generator, Outcome, features_from_case
        case_data = (json.loads((case / 'case.json').read_text())
                     if (case / 'case.json').exists() else {})
        netlist_json = case / 'fuzzed_netlist.json'
        v2_seed = int(hashlib.sha256(
            f'{args.seed}:{info["seed"]}:{digest(source)}:v2'.encode()).hexdigest()[:16], 16)
        campaign = None
        campaign_path = getattr(args, 'campaign_state', None)
        if campaign_path and campaign_path.is_file():
            campaign = CampaignState.from_dict(json.loads(campaign_path.read_text()))
        v2_generator = Generator(
            features_from_case(case_data, netlist_json if netlist_json.is_file() else None),
            seed=v2_seed, campaign=campaign)
    elif args.sequence_mode == 'random-plan':
        # Pure random: no uniqueness filter, no coverage, no feedback.
        from random_plan import random_stages
        for number in range(1, args.variants + 1):
            plans.append((f'random-{number:03d}', random_stages(rng)))
    elif not args.paired_search:
        for number in range(1, args.variants + 1):
            for _ in range(1000):
                plan = skeleton_sequence(rng) if skeleton else sequence('variant', rng)
                signature = plan_signature(plan)
                if signature not in seen:
                    seen.add(signature)
                    plans.append((f'variant-{number:03d}', plan))
                    break
            else:
                raise RuntimeError('Could not generate a unique candidate')
    rows = []
    if args.paired_search:
        stream = paired_plans(rng, args.variants, rows, output)
    elif v2_generator is not None:
        def v2_variants():
            for number in range(1, args.variants + 1):
                if v2_generator.should_stop():
                    break
                plan = v2_generator.next_plan()
                name = f'variant-{number:03d}'
                v2_plans[name] = plan
                v2_info[name] = {
                    'coverage_complete': v2_generator.coverage_complete(),
                    'coverage_remaining': v2_generator.coverage_remaining(),
                    'priority_complete': v2_generator.priority_coverage_complete(),
                    'priority_remaining': v2_generator.priority_coverage_remaining(),
                    'tier0_complete': v2_generator.tier0_coverage_complete(),
                    'tier0_remaining': v2_generator.tier0_coverage_remaining(),
                    'tier1_complete': v2_generator.tier1_coverage_complete(),
                    'tier1_remaining': v2_generator.tier1_coverage_remaining(),
                    'last_similarity': v2_generator.last_similarity,
                    'stats': dict(v2_generator.stats),
                    'known_groups': len(v2_generator.known_groups),
                    'known_root_causes': sorted(v2_generator.known_root_causes),
                    'length_scale': v2_generator.length_scale,
                    'controls_hit': v2_generator.controls_hit,
                    'plans_since_new_group': v2_generator.plans_since_new_group,
                    'retired_actions': sorted(v2_generator.policy.retired),
                    'pre_actions': len(plan.pre),
                    'mid_actions': len(plan.mid),
                    'post_sampled_actions': sum(not action.key.startswith('automatic:')
                                                for action in plan.post),
                    'place': plan.place.commands[0],
                    'route': plan.route.commands[0],
                }
                yield name, plan.to_stages(), 'skeleton_random_v2', None
        controls = ((name, plan, 'control', None) for name, plan in plans)
        stream = chain(controls, v2_variants())
    else:
        if args.sequence_mode == 'random-plan':
            candidate_method = 'pure_random'
        else:
            candidate_method = 'skeleton_random' if skeleton else 'independent_random'
        stream = ((name, plan, candidate_method if name.startswith(('variant-', 'random-')) else 'control', None)
                  for name, plan in plans)
    if candidate_limit is not None:
        stream = islice(stream, candidate_limit + 2)
    for name, stages, method, parent in stream:
        if STOP:
            break
        folder = output / name
        folder.mkdir(exist_ok=True)
        result_file = folder / 'result.json'
        if result_file.exists():
            cached = json.loads(result_file.read_text())
            expected = cached.get('artifact_sha256')
            if not expected or artifact_hashes(folder) != expected:
                raise ValueError(f'{folder}: saved artifacts missing or modified; choose a new --run-name')
            rows.append(cached)
            if v2_generator is not None:
                cached_mismatch = mismatch_signature(folder) or cached.get('mismatch')
                if cached_mismatch is not None:
                    cached_mismatch = (cached_mismatch[0], tuple(cached_mismatch[1]))
                cached_feedback = cached.get('feedback', {})
                cached_plan = v2_plans.get(name)
                outcome = Outcome(
                    status=cached.get('status', ''),
                    mismatch=cached_mismatch,
                    export_hash=cached.get('export_hash'),
                    crash=bool(cached.get('crash',
                                          cached.get('vivado', {}).get('returncode') in (134, 139))),
                    failure_kind=cached.get('failure_kind'),
                    root_cause=cached.get('root_cause'),
                    functional_export_changed=bool(cached_feedback.get('functional_export_changed', 0)),
                    cell_state_changed=bool(cached_feedback.get('cell_state_changed', 0)),
                    net_routes_changed=bool(cached_feedback.get('net_routes_changed', 0)),
                    changed_actions=(cached_plan.changed_action_keys(
                        cached_feedback.get('changed_commands', [])) if cached_plan else ()),
                    efficacy_known='recorded_steps' in cached_feedback,
                    tool_seconds=float(cached.get('tool_seconds', 0.0)),
                    final_export_changed=(True if cached.get('same_export_as_original') is False
                                          else False if cached.get('same_export_as_original') is True
                                          else None),
                )
                if name in v2_plans:
                    v2_generator.record_outcome(v2_plans[name], outcome)
                else:
                    v2_generator.record_known_group(outcome)
            continue
        if not wait_for_resources(args, output):
            break
        (folder / 'logs').mkdir(exist_ok=True)
        for filename in ('fuzzed_netlist.v', 'fuzzed_netlist.json', 'fuzzed_netlist_stats.json', 'settings.toml', 'cells.yaml', 'case.json', 'seed.txt'):
            if (case / filename).is_file():
                shutil.copy2(case / filename, folder / filename)
        for dot in case.glob('fuzzed_netlist*.dot'):
            shutil.copy2(dot, folder / dot.name)
        shutil.copy2(model, folder / 'cell_sim.v')
        reusable = folder / 'source_artifacts'
        reusable.mkdir(exist_ok=True)
        for filename in ('impl.tcl', 'synth.v', 'impl.v', 'eq_top.v', 'eq_top_tb.cpp',
                         'struct_check.ys', 'miter.ys'):
            if (case / filename).is_file():
                shutil.copy2(case / filename, reusable / filename)
        write_json(folder / 'sequence.json', stages)
        original_plan = plans[0][1]
        changes = {}
        for stage in dict.fromkeys((*stages, *original_plan)):
            before = original_plan.get(stage, [])
            commands = stages.get(stage, [])
            if before != commands:
                changes[stage] = {'before': before, 'after': commands,
                                  'added': list((Counter(commands) - Counter(before)).elements()),
                                  'removed': list((Counter(before) - Counter(commands)).elements())}
        write_json(folder / 'plan.json', {'input_case': case.name, 'sequence': name,
                   'generation': method, 'stage_order': list(stages),
                   'parent_sequence': parent, 'changes_from_original': changes})
        (folder / 'impl.tcl').write_text(generate_tcl(
            stages, info, args.threads,
            skeleton=method in ('skeleton_random', 'skeleton_random_v2')))
        if candidate_limit is not None:
            print(f'{case.name} [{args.run_name}] {name}: starting', flush=True)
        vivado = execute([args.vivado_bin, '-mode', 'batch', '-log', 'logs/vivado.log', '-journal',
                          'logs/vivado.jou', '-source', 'impl.tcl'], folder,
                         folder / 'logs/console.log', args.timeout)
        result = {'case': case.name, 'name': name, 'directory': str(folder), 'vivado': vivado}
        result['method'] = method
        result['parent_sequence'] = parent
        if name in v2_info:
            result['v2'] = v2_info[name]
        result['feedback'] = collect_feedback(folder, stages)
        log = (folder / 'logs/console.log').read_text()
        if vivado['state'] != 'finished':
            result['status'] = 'implementation_' + vivado['state']
        elif vivado['returncode'] != 0 or not re.search(r'^VARIANT_COMPLETE$', log, re.M):
            result['status'] = 'implementation_error'
        else:
            result['export_hash'] = hashlib.sha256(normalized(folder / 'impl.v').encode()).hexdigest()
            result['verification'] = verify(folder, info, args)
            result['status'] = result['verification']['status']
            original = output / 'original/impl.v'
            result['same_export_as_original'] = original.exists() and normalized(original) == normalized(folder / 'impl.v')
            if args.sequence_mode == 'random-plan' and name.startswith('random-'):
                result['prepost_status'] = result['status']
                ov = compare_original_vs_random(folder, original, info, args)
                result.update(ov)
                result['ov_mismatch_cycles'] = ((ov.get('ov') or {}).get('mismatch_cycles'))
                if ov.get('ov_status'):
                    result['status'] = ov['ov_status']
        result['crash'] = (result.get('vivado', {}).get('returncode') in (134, 139)
                           or 'Abnormal program termination' in log)
        result['tool_seconds'] = float(
            result.get('vivado', {}).get('seconds', 0)
            + result.get('verification', {}).get('execution', {}).get('seconds', 0))
        result['failure_kind'] = classify_failure(vivado, log)
        if result['status'].endswith('interrupted'):
            write_json(folder / 'interrupted.json', result)
            break
        result['mismatch'] = mismatch_signature(folder)
        root_cause = None
        if (v2_generator is not None and name in v2_plans
                and result.get('mismatch') is not None
                and result['mismatch'] not in v2_generator.known_groups):
            root_cause = classify_root_cause(
                case, v2_plans[name], info, args,
                result['mismatch'], v2_generator)
            result['root_cause'] = root_cause
        if v2_generator is not None:
            mismatch = result['mismatch']
            if mismatch is not None:
                mismatch = (mismatch[0], tuple(mismatch[1]))
            feedback = result.get('feedback', {})
            action_plan = v2_plans.get(name)
            outcome = Outcome(
                status=result.get('status', ''),
                mismatch=mismatch,
                export_hash=result.get('export_hash'),
                crash=bool(result.get('crash')),
                failure_kind=result.get('failure_kind'),
                root_cause=root_cause,
                functional_export_changed=bool(feedback.get('functional_export_changed', 0)),
                cell_state_changed=bool(feedback.get('cell_state_changed', 0)),
                net_routes_changed=bool(feedback.get('net_routes_changed', 0)),
                changed_actions=(action_plan.changed_action_keys(
                    feedback.get('changed_commands', [])) if action_plan else ()),
                efficacy_known='recorded_steps' in feedback,
                tool_seconds=float(result.get('tool_seconds', 0.0)),
                final_export_changed=(True if result.get('same_export_as_original') is False
                                      else False if result.get('same_export_as_original') is True
                                      else None),
            )
            if name in v2_plans:
                v2_generator.record_outcome(v2_plans[name], outcome)
            else:
                v2_generator.record_known_group(outcome)
            if name in v2_info:
                v2_info[name].update({
                    'coverage_complete': v2_generator.coverage_complete(),
                    'coverage_remaining': v2_generator.coverage_remaining(),
                    'priority_complete': v2_generator.priority_coverage_complete(),
                    'priority_remaining': v2_generator.priority_coverage_remaining(),
                    'tier0_complete': v2_generator.tier0_coverage_complete(),
                    'tier0_remaining': v2_generator.tier0_coverage_remaining(),
                    'tier1_complete': v2_generator.tier1_coverage_complete(),
                    'tier1_remaining': v2_generator.tier1_coverage_remaining(),
                    'known_groups': len(v2_generator.known_groups),
                    'known_root_causes': sorted(v2_generator.known_root_causes),
                    'length_scale': v2_generator.length_scale,
                    'controls_hit': v2_generator.controls_hit,
                    'plans_since_new_group': v2_generator.plans_since_new_group,
                    'retired_actions': sorted(v2_generator.policy.retired),
                    'action_efficacy': {
                        key: {
                            'attempts': attempts,
                            'effects': v2_generator.action_effects[key],
                            'rate': (v2_generator.action_effects[key] / attempts
                                     if attempts else 0.0),
                        }
                        for key, attempts in sorted(v2_generator.action_attempts.items())
                    },
                    'stats': dict(v2_generator.stats),
                })
                result['v2'] = v2_info[name]
                if result.get('mismatch') is not None:
                    group = (result['mismatch'][0], tuple(result['mismatch'][1]))
                    mapped = v2_generator.root_causes.get(group)
                    if mapped:
                        v2_info[name]['root_cause'] = mapped
                        result['root_cause'] = mapped
                        result['v2'] = v2_info[name]
        result['artifact_sha256'] = artifact_hashes(folder)
        write_json(result_file, result)
        rows.append(result)
        print(f'{case.name} [{args.run_name}] {name}: {result["status"]}', flush=True)
        save_summary(output, rows)
        if (args.stop_on_ov and args.sequence_mode == 'random-plan'
                and name.startswith('random-')
                and result.get('ov_status') == 'ov_mismatch'):
            write_json(output / 'netlist-status.json', {
                'status': 'hit',
                'first_hit_variant': name,
                'ov_status': result.get('ov_status'),
                'ov': result.get('ov'),
                'random_variants_completed': sum(
                    1 for row in rows if row.get('name', '').startswith('random-')),
                'stopped_early': True,
            })
            break
        if args.paired_search and len(rows) - 2 in (64, 128, 256):
            count = (len(rows) - 2) // 2
            checkpoint = {}
            for arm in ('independent_random', 'parent_mutation'):
                group = [r for r in rows if r.get('method') == arm]
                checkpoint[arm] = {'count': len(group), 'statuses': dict(Counter(r['status'] for r in group)),
                                   'distinct_functional_exports': len({r['export_hash'] for r in group if r.get('export_hash')}),
                                   'tool_seconds': sum(r['vivado']['seconds'] + r.get('verification', {}).get('execution', {}).get('seconds', 0) for r in group)}
            write_json(output / f'checkpoint-{count}.json', checkpoint)
    if args.stop_on_ov and args.sequence_mode == 'random-plan':
        status_path = output / 'netlist-status.json'
        if not status_path.exists():
            random_rows = [row for row in rows if row.get('name', '').startswith('random-')]
            statuses = Counter(row.get('ov_status') for row in random_rows)
            values = [value for value in statuses if value]
            if not random_rows or not values:
                status = 'inconclusive'
            elif all(value == 'ov_same' for value in values):
                status = 'clean'
            else:
                status = 'inconclusive'
            write_json(status_path, {
                'status': status,
                'first_hit_variant': None,
                'random_variants_completed': len(random_rows),
                'ov_status_counts': {str(k): v for k, v in statuses.items()},
                'stopped_early': False,
            })
    if v2_generator is not None and getattr(args, 'campaign_state', None):
        write_json(args.campaign_state, v2_generator.export_campaign().to_dict())
    if v2_generator is not None:
        write_json(output / 'v2-progress.json', {
            'features': dict(v2_generator.policy.features.__dict__),
            'coverage_counts': dict(v2_generator.coverage.counts),
            'full_keys': sorted(v2_generator.coverage.keys),
            'priority_keys': sorted(v2_generator.coverage.priority_keys),
            'priority_remaining': v2_generator.coverage.priority_remaining(),
            'tier0_keys': sorted(v2_generator.coverage.tier0_keys),
            'tier0_remaining': v2_generator.coverage.tier0_remaining(),
            'tier1_keys': sorted(v2_generator.coverage.tier1_keys),
            'tier1_remaining': v2_generator.coverage.tier1_remaining(),
            'full_remaining': v2_generator.coverage.remaining(),
            'known_groups': len(v2_generator.known_groups),
            'known_root_causes': sorted(v2_generator.known_root_causes),
            'controls_hit': v2_generator.controls_hit,
            'retired_actions': sorted(v2_generator.policy.retired),
            'action_efficacy': {
                key: {
                    'attempts': attempts,
                    'effects': v2_generator.action_effects[key],
                    'rate': (v2_generator.action_effects[key] / attempts if attempts else 0.0),
                }
                for key, attempts in sorted(v2_generator.action_attempts.items())
            },
            'stats': dict(v2_generator.stats),
        })
    if v2_generator is not None and v2_generator.should_stop():
        reason = ('coverage'
                  if v2_generator.coverage_stop and v2_generator.coverage.complete()
                  else 'saturation')
        write_json(output / 'v2-stop.json', {
            'reason': reason,
            'variants': len(v2_plans),
            'priority_complete': v2_generator.priority_coverage_complete(),
            'priority_remaining': v2_generator.priority_coverage_remaining(),
            'tier0_complete': v2_generator.tier0_coverage_complete(),
            'tier0_remaining': v2_generator.tier0_coverage_remaining(),
            'tier1_complete': v2_generator.tier1_coverage_complete(),
            'tier1_remaining': v2_generator.tier1_coverage_remaining(),
            'full_coverage_complete': v2_generator.coverage_complete(),
            'full_remaining': v2_generator.coverage_remaining(),
            'coverage_complete': v2_generator.coverage_complete(),
            'controls_hit': v2_generator.controls_hit,
            'known_groups': len(v2_generator.known_groups),
            'known_root_causes': sorted(v2_generator.known_root_causes),
            'plans_since_new_group': v2_generator.plans_since_new_group,
            'retired_actions': sorted(v2_generator.policy.retired),
            'stats': dict(v2_generator.stats),
        })
    save_summary(output, rows)
    return rows


def save_summary(output, rows):
    fields = ['case', 'name', 'status', 'prepost_status', 'ov_status', 'ov_mismatch_cycles',
              'same_export_as_original', 'directory']
    with (output / 'results.csv.tmp').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    (output / 'results.csv.tmp').replace(output / 'results.csv')
    write_json(output / 'summary.json', {'completed': len(rows), 'counts': dict(Counter(row['status'] for row in rows))})


def continuous_run(args, version, tools):
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    rows = []
    pending = []
    for case in sorted(output.glob('case-*')):
        if (case / 'case_complete.json').exists():
            for path in sorted((case / 'variants' / args.run_name).glob('*/result.json')):
                cached = json.loads(path.read_text())
                if cached.get('artifact_sha256') != artifact_hashes(path.parent):
                    raise ValueError(f'{path.parent}: saved artifacts missing or modified')
                rows.append(cached)
        else:
            pending.append(case)
    completed = 0
    print(f'Continuous output: {output}', flush=True)
    print(f'Each input runs {args.variants} random variants and 2 controls. Ctrl+C stops the process group.', flush=True)
    while not STOP and (args.max_cases is None or completed < args.max_cases):
        if not wait_for_resources(args, output):
            break
        if pending:
            case = pending.pop(0)
            info = json.loads((case / 'case.json').read_text())
        else:
            seed = secrets.randbits(32)
            case = output / f'case-{time.time_ns()}-0x{seed:08x}'
            case.mkdir()
            info = {'seed': hex(seed), 'top': 'top', 'clock_period': args.clock_period, 'part': args.part}
            write_json(case / 'case.json', info)
            for source, name in [(ROOT / 'config/settings.toml', 'settings.toml'),
                                 (ROOT / 'hardware/xilinx/cells.yaml', 'cells.yaml'),
                                 (ROOT / 'hardware/xilinx/cell_sim.v', 'cell_sim.v'),
                                 (ROOT / 'flows/vivado/impl.tcl', 'impl.tcl')]:
                shutil.copy2(source, case / name)
        (case / 'logs').mkdir(exist_ok=True)
        generated = case / 'generation.json'
        if not generated.exists():
            print(f'Generating {case.name}', flush=True)
            result = execute([args.fuznet_bin, 'generate', '-l', 'cells.yaml', '-c', 'settings.toml',
                              '-s', str(int(info['seed'], 0)), '-v', '-j', '-o', 'fuzzed_netlist'],
                             case, case / 'logs/fuznet.log', 120)
            if STOP:
                break
            write_json(generated, result)
        else:
            result = json.loads(generated.read_text())
        if result['state'] != 'finished' or result['returncode'] != 0:
            print(f'Generation failed; preserved {case}', flush=True)
            write_json(case / 'case_complete.json', {'status': 'generation_failed'})
            completed += 1
            time.sleep(2)
            continue
        results = run_case(case, args, version, tools)
        rows.extend(results)
        save_summary(output, rows)
        if STOP:
            break
        if len(results) != args.variants + 2:
            raise RuntimeError(f'{case}: incomplete sequence count')
        write_json(case / 'case_complete.json', {'status': 'complete', 'sequences': len(results)})
        completed += 1
    save_summary(output, rows)


def parallel_run(args):
    """Each process owns its signals, subprocesses and input directories."""
    output = args.output.resolve()
    handles = []
    try:
        for index in range(1, args.workers + 1):
            if STOP:
                break
            folder = output / f'worker-{index}'
            folder.mkdir(exist_ok=True)
            log = (folder / 'console.log').open('a')
            handles.append(log)
            command = [sys.executable, str(Path(__file__).resolve()), '--continuous', '--workers', '1',
                       '--output', str(folder), '--vivado-bin', args.vivado_bin,
                       '--fuznet-bin', args.fuznet_bin, '--variants', str(args.variants),
                       '--threads', str(args.threads), '--seed', str(args.seed),
                       '--run-name', args.run_name, '--sequence-mode', args.sequence_mode,
                       '--clock-period', str(args.clock_period),
                       '--timeout', str(args.timeout), '--verify-timeout', str(args.verify_timeout),
                       '--min-memory-gib', str(args.min_memory_gib), '--min-disk-gib', str(args.min_disk_gib)]
            if args.max_cases is not None:
                command += ['--max-cases', str(args.max_cases)]
            worker = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                      start_new_session=True)
            WORKERS.append(worker)
            print(f'Worker {index} PID {worker.pid}: {folder}', flush=True)
        write_json(output / 'workers.json', {'workers': args.workers, 'threads_each': args.threads,
                   'manager_pid': os.getpid(), 'pids': [worker.pid for worker in WORKERS]})
        previous_count = -1
        while not STOP:
            rows = [json.loads(path.read_text()) for path in output.glob('worker-*/case-*/variants/*/*/result.json')]
            save_summary(output, rows)
            if len(rows) != previous_count:
                print(f'Completed sequences: {len(rows)}; {dict(Counter(row["status"] for row in rows))}', flush=True)
                previous_count = len(rows)
            failed = [worker for worker in WORKERS if worker.poll() not in (None, 0)]
            if failed:
                raise RuntimeError('A worker exited with an error; inspect worker-*/console.log')
            if all(worker.poll() is not None for worker in WORKERS):
                break
            time.sleep(2)
    finally:
        for worker in WORKERS:
            if worker.poll() is None:
                worker.send_signal(signal.SIGTERM)
        for worker in WORKERS:
            try:
                worker.wait(timeout=12)
            except subprocess.TimeoutExpired:
                terminate(worker)
        for handle in handles:
            handle.close()
        rows = [json.loads(path.read_text()) for path in output.glob('worker-*/case-*/variants/*/*/result.json')]
        save_summary(output, rows)
        WORKERS.clear()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cases', type=Path, nargs='*', help='Saved case directories containing fuzzed_netlist.v')
    parser.add_argument('--continuous', action='store_true', help='Generate new netlists and run until Ctrl+C')
    parser.add_argument('--workers', type=int, default=1, help='Concurrent input workers in continuous mode')
    parser.add_argument('--output', type=Path, help='Continuous campaign directory')
    parser.add_argument('--fuznet-bin', default=os.environ.get('FUZNET_BIN', 'fuznet'))
    parser.add_argument('--max-cases', type=int, help='Optional finite number of inputs for validation')
    parser.add_argument('--vivado-bin', default=os.environ.get('VIVADO_BIN', 'vivado'))
    parser.add_argument('--variants', type=int, default=4, help='Random variants per input, plus two controls')
    parser.add_argument('--seed', type=int, default=20261125, help='Parameter selection seed')
    parser.add_argument('--sequence-mode',
                        choices=('fixed', 'skeleton-random', 'skeleton-random-v2', 'random-plan'),
                        default='fixed',
                        help='Use fixed stages, the old skeleton sampler, the v2 generator, or the pure-random legal sampler')
    parser.add_argument('--run-name', help='Variant output subdirectory (defaults to the sequence mode version)')
    parser.add_argument('--part', default='xc7a35ticsg324-1L', choices=['xc7a35ticsg324-1L'])
    parser.add_argument('--clock-period', type=float, default=10.0, help='Fallback when old metadata lacks the clock')
    parser.add_argument('--threads', type=int, default=2)
    parser.add_argument('--timeout', type=float, default=600, help='Vivado seconds per sequence')
    parser.add_argument('--verify-timeout', type=float, default=180, help='Verification seconds per sequence')
    parser.add_argument('--ov-cycles', type=int, default=1000,
                        help='Cycles for direct original-vs-random post-opt comparison')
    parser.add_argument('--ov-timeout', type=int, default=600,
                        help='Seconds allowed for one direct O/V comparison')
    parser.add_argument('--stop-on-ov', action='store_true',
                        help='Stop this netlist at the first ov_mismatch and write netlist-status.json')
    parser.add_argument('--min-memory-gib', type=float, default=4)
    parser.add_argument('--min-disk-gib', type=float, default=5)
    parser.add_argument('--campaign-state', type=Path,
                        help='Persistent v2 campaign state shared across sequential cases')
    parser.add_argument('--paired-search', action='store_true', help='Compare independent and feedback-guided sequences; --variants is the budget per method')
    args = parser.parse_args()
    if args.output is None:
        directory = ('continuous-random-plan'
                     if args.sequence_mode == 'random-plan'
                     else 'continuous-skeleton-random-v2'
                     if args.sequence_mode in ('skeleton-random', 'skeleton-random-v2')
                     else 'continuous-variants')
        args.output = ROOT / 'logs' / directory
    if args.run_name is None:
        args.run_name = ('random-plan'
                         if args.sequence_mode == 'random-plan'
                         else 'skeleton-random-v2'
                         if args.sequence_mode in ('skeleton-random', 'skeleton-random-v2')
                         else 'fixed-stages-v1')
    if args.paired_search and args.sequence_mode != 'fixed':
        parser.error('--paired-search requires --sequence-mode fixed')
    if args.paired_search and args.continuous:
        parser.error('--paired-search requires fixed saved inputs')
    if bool(args.cases) == args.continuous:
        parser.error('Choose saved case directories or --continuous')
    if args.max_cases is not None and (not args.continuous or args.max_cases < 1):
        parser.error('--max-cases requires --continuous and a positive count')
    if args.workers < 1 or (args.workers != 1 and not args.continuous):
        parser.error('--workers must be positive and requires --continuous for parallel operation')
    if args.variants < 1 or args.threads < 1 or any(not math.isfinite(v) or v <= 0 for v in (args.timeout, args.verify_timeout, args.clock_period, args.min_memory_gib, args.min_disk_gib)):
        parser.error('Counts and resource limits must be positive')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', args.run_name):
        parser.error('--run-name must contain letters, digits, underscores or hyphens')
    for executable in (args.vivado_bin, 'yosys', 'verilator', 'make', 'g++'):
        if shutil.which(executable) is None:
            parser.error(f'{executable} unavailable; enter nix develop first')
    args.vivado_bin = str(Path(shutil.which(args.vivado_bin)).resolve())
    if args.continuous:
        generator = shutil.which(args.fuznet_bin)
        if generator is None:
            parser.error('fuznet unavailable; enter nix develop first')
        args.fuznet_bin = str(Path(generator).resolve())
    for case in args.cases:
        if not (case / 'fuzzed_netlist.v').is_file():
            parser.error(f'{case}: fuzzed_netlist.v not found')
    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    version = command_version(args.vivado_bin)
    tools = verification_tools()
    if args.continuous:
        args.output.mkdir(parents=True, exist_ok=True)
        with (args.output / 'campaign.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError('This continuous output directory is already running') from error
            if args.workers > 1:
                parallel_run(args)
            else:
                continuous_run(args, version, tools)
        return 130 if STOP else 0
    for case in args.cases:
        if STOP:
            break
        case = case.resolve()
        lock_directory = case / 'variants'
        lock_directory.mkdir(exist_ok=True)
        with (lock_directory / (args.run_name + '.lock')).open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError(f'{case}: this --run-name is already running') from error
            run_case(case, args, version, tools)
    return 130 if STOP else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
