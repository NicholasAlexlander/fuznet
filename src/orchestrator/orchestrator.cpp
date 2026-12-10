#include "orchestrator.hpp"

#include <chrono>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <random>
#include <thread>
#include <toml++/toml.h>
#include <nlohmann/json.hpp>

using namespace std::chrono_literals;

namespace fuznet {

Orchestrator::Orchestrator(const std::string& lib_yaml,
                           const std::string& config_toml,
                           unsigned           seed,
                           bool               verbose,
                           bool               animate,
                           bool               json_stats,
                           const std::string& profile)
    : library_yaml(lib_yaml),
      config_toml(config_toml),
      profile_path(profile),
      seed(seed),
      rng(seed),
      library(lib_yaml, rng),
      netlist(library, rng),
      verbose(verbose),
      animate(animate),
      json_stats(json_stats)
    {

    commands = {
        { new AddRandomModule(netlist),              1.0 },
        { new AddExternalNet(netlist),               1.0 },
        { new AddUndriveNet(netlist),                1.0 },
        { new DriveUndrivenNet(netlist, 0.3, 0.3),   1.0 },
        { new DriveUndrivenNets(netlist, 0.3, 0.3),  1.0 },
        { new BufferUnconnectedOutputs(netlist),     1.0 }
    };

    load_config();
    load_profile();
    netlist.set_generation_profile(profile_targets, profile_max_counts);

    std::poisson_distribution<int> undriven_dist (start_undriven_lambda);
    std::poisson_distribution<int> input_dist    (start_input_lambda);

    netlist.add_undriven_nets(NetType::LOGIC, undriven_dist(rng));
    netlist.add_external_nets(input_dist(rng));

    std::vector<double> weights;
    for (const auto& entry : commands) weights.push_back(entry.weight);
    weight_dist = std::discrete_distribution<int>(weights.begin(), weights.end());
}

void Orchestrator::load_config() {
    auto cfg = toml::parse_file(config_toml);

    for (auto& entry : commands) {
        auto node = entry.cmd->name();
        if (!cfg["priorities"][node]) {
            std::cerr << "Warning: command '" << node << "' not in config, weight 0\n";
            continue;
        }
        entry.weight = cfg["priorities"][node].value_or(0.0);
    }

    auto set              = cfg["settings"];
    max_iter              = set["max_iter"].value_or(10'000);
    stop_iter_lambda      = set["stop_iter_lambda"].value_or(20);
    start_input_lambda    = set["start_input_lambda"].value_or(5);
    start_undriven_lambda = set["start_undriven_lambda"].value_or(5);
    seq_mod_prob          = set["prob_sequential_module"].value_or(0.2);
    seq_port_prob         = set["prob_sequential_port"].value_or(0.2);

    DriveUndrivenNet*  drive_one   = nullptr;
    DriveUndrivenNets* drive_many  = nullptr;

    for (auto& entry : commands) {
        if (std::string(entry.cmd->name()) == "DriveUndrivenNet")   drive_one  = static_cast<DriveUndrivenNet*>(entry.cmd);
        if (std::string(entry.cmd->name()) == "DriveUndrivenNets")  drive_many = static_cast<DriveUndrivenNets*>(entry.cmd);
    }
    if (drive_one)  {
        drive_one->seq_mod_prob  = seq_mod_prob;
        drive_one->seq_port_prob = seq_port_prob;
    }
    if (drive_many) {
        drive_many->seq_mod_prob = seq_mod_prob;
        drive_many->seq_port_prob = seq_port_prob;
    }

    if (!verbose) return;

    std::cout << "\n=== settings: " << config_toml << " ===\n";
    std::cout << "max_iter:                 " << max_iter              << '\n';
    std::cout << "stop_iter_lambda:         " << stop_iter_lambda      << '\n';
    std::cout << "start_input_lambda:       " << start_input_lambda    << '\n';
    std::cout << "start_undriven_lambda:    " << start_undriven_lambda << '\n';
    std::cout << "prob_sequential_module:   " << seq_mod_prob          << "\n";
    std::cout << "prob_sequential_port:     " << seq_port_prob         << "\n\n";
    std::cout << "      --- command weights ---\n";
    for (const auto& entry : commands)
    std::cout << std::left << std::setw(26) << entry.cmd->name() << " : " << entry.weight << '\n';
    std::cout << "======== Configuration Loaded ========\n";
    std::cout << "======================================\n\n";
}

void Orchestrator::load_profile() {
    if (profile_path.empty()) return;

    auto cfg = toml::parse_file(profile_path);
    profile_enabled = true;

    if (auto value = cfg["max_iter"].value<int64_t>())
        max_iter = static_cast<int>(*value);
    if (auto value = cfg["stop_iter_lambda"].value<int64_t>())
        stop_iter_lambda = static_cast<int>(*value);
    if (auto value = cfg["start_input_lambda"].value<int64_t>())
        start_input_lambda = static_cast<int>(*value);
    if (auto value = cfg["start_undriven_lambda"].value<int64_t>())
        start_undriven_lambda = static_cast<int>(*value);
    if (auto value = cfg["prob_sequential_module"].value<double>())
        seq_mod_prob = *value;
    if (auto value = cfg["prob_sequential_port"].value<double>())
        seq_port_prob = *value;
    if (auto value = cfg["max_inputs"].value<int64_t>())
        profile_max_inputs = static_cast<int>(*value);
    if (auto value = cfg["max_outputs"].value<int64_t>())
        profile_max_outputs = static_cast<int>(*value);

    auto load_counts = [&](const char* key, std::map<std::string, int>& destination) {
        if (!cfg[key]) return;
        auto table = cfg[key].as_table();
        if (!table)
            throw std::runtime_error(std::string("Profile section is not a table: ") + key);
        for (const auto& [name, node] : *table) {
            auto value = node.value<int64_t>();
            if (!value)
                throw std::runtime_error(std::string("Profile value is not an integer: ") +
                                         key + "." + std::string(name.str()));
            destination[std::string(name.str())] = static_cast<int>(*value);
        }
    };
    load_counts("targets", profile_targets);
    load_counts("max_counts", profile_max_counts);
    load_counts("weights", profile_weights);
    load_counts("priorities", profile_priorities);
    if (!profile_weights.empty())
        library.apply_module_weights(profile_weights);
    for (const auto& [name, weight] : profile_priorities) {
        auto entry = std::find_if(commands.begin(), commands.end(),
            [&](const Entry& candidate) { return candidate.cmd->name() == name; });
        if (entry == commands.end())
            throw std::runtime_error("Profile priority command not found: " + name);
        entry->weight = weight;
    }

    if (auto table = cfg["structures"].as_table()) {
        for (const auto& [name, node] : *table) {
            const auto* entry = node.as_table();
            if (!entry)
                throw std::runtime_error("Invalid structure entry: " + std::string(name.str()));
            StructureSpec structure;
            structure.type = (*entry)["type"].value_or(std::string{"chain"});
            structure.module = (*entry)["module"].value_or(std::string{});
            structure.length = static_cast<int>((*entry)["length"].value_or<int64_t>(0));
            structure.data_input = (*entry)["data_input"].value_or(std::string{"D"});
            structure.data_output = (*entry)["data_output"].value_or(std::string{"Q"});
            structure.feedback = (*entry)["feedback"].value_or(false);
            structure.lut = (*entry)["lut"].value_or(std::string{"LUT2"});
            structure.ff = (*entry)["ff"].value_or(std::string{"FDRE"});
            structure.value = (*entry)["value"].value_or(false);
            if (structure.type == "chain") {
                if (structure.module.empty() || structure.length <= 0)
                    throw std::runtime_error("Invalid chain structure: " + std::string(name.str()));
            } else if (structure.type == "constant_lut_ff") {
                if (structure.lut.empty() || structure.ff.empty())
                    throw std::runtime_error("Invalid constant_lut_ff structure: " + std::string(name.str()));
            } else {
                throw std::runtime_error("Unknown structure type: " + structure.type);
            }
            profile_structures.push_back(std::move(structure));
        }
    }

    for (const auto& structure : profile_structures) {
        auto validate_module = [&](const std::string& name) {
            try {
                library.get_module(name);
            } catch (const std::exception&) {
                throw std::runtime_error("Structure module is not in the cell library: " + name);
            }
        };
        if (structure.type == "chain") {
            validate_module(structure.module);
            auto max_it = profile_max_counts.find(structure.module);
            if (max_it != profile_max_counts.end() && max_it->second < structure.length)
                throw std::runtime_error("Structure length exceeds max_count for " +
                                         structure.module);
        } else {
            validate_module(structure.lut);
            validate_module(structure.ff);
        }
    }

    if (max_iter < 1 || start_input_lambda < 0 || start_undriven_lambda < 0 ||
        profile_max_inputs < 0 || profile_max_outputs < 0)
        throw std::runtime_error("Invalid negative or zero value in generation profile");
}

void Orchestrator::validate_profile_limits() const {
    if (profile_max_inputs == 0 && profile_max_outputs == 0) return;
    const auto stats = netlist.get_stats();
    if (profile_max_inputs > 0 && stats.input_nets > profile_max_inputs)
        throw std::runtime_error("Generated netlist exceeds profile max_inputs: " +
                                 std::to_string(stats.input_nets) + " > " +
                                 std::to_string(profile_max_inputs));
    if (profile_max_outputs > 0 && stats.output_nets > profile_max_outputs)
        throw std::runtime_error("Generated netlist exceeds profile max_outputs: " +
                                 std::to_string(stats.output_nets) + " > " +
                                 std::to_string(profile_max_outputs));
}

void Orchestrator::run(const std::string& output_prefix) {
    std::poisson_distribution<int> stop_dist(stop_iter_lambda);
    int iterations = std::min(stop_dist(rng), max_iter);

    std::string verilog_path = output_prefix + ".v";

    auto dump_dot = [&](int iter = 0) {
        std::ofstream file(output_prefix + "_iter" + std::to_string(iter) + ".dot", std::ios::trunc);
        netlist.emit_dotfile(file, "top");
        file.close();
    };

    netlist.add_initial_nets();
    if (animate) dump_dot(0);

    for (int i = 0; i < iterations; ++i) {
        commands[weight_dist(rng)].cmd->execute();
        if (animate) dump_dot(i + 1);
    }

    for (const auto& structure : profile_structures) {
        if (structure.type == "chain")
            netlist.add_chain(structure.module, structure.length,
                              structure.data_input, structure.data_output,
                              structure.feedback);
        else if (structure.type == "constant_lut_ff")
            netlist.add_constant_lut_ff(structure.lut, structure.ff,
                                        structure.value);
    }
    netlist.fill_generation_targets();
    netlist.drive_undriven_nets(seq_mod_prob, seq_port_prob);
    netlist.buffer_unconnected_outputs();
    netlist.ensure_observable_output();
    if (profile_enabled && !netlist.generation_profile_complete())
        throw std::runtime_error("Generated netlist did not satisfy profile targets");
    validate_profile_limits();

    std::ofstream v(verilog_path);
    netlist.emit_verilog(v, "top");
    
    dump_dot(iterations + 1);

    nlohmann::json json_save;
    json_save["new"] = netlist.json();
    std::ofstream json_file(output_prefix + ".json");
    json_file << std::setw(4) << json_save << std::endl;
    json_file.close();

    if(verbose) {
        std::cout << "======== Netlist Generated =========\n";
        netlist.print();
        std::cout << "====================================\n\n";
    }

    if (json_stats)
        json_dump(output_prefix);
}

void Orchestrator::json_dump(const std::string& output_prefix) const {
    nlohmann::json json_data;

    json_data["library"] = library_yaml;
    json_data["config"] = config_toml;
    json_data["profile"] = profile_path;
    json_data["seed"] = seed;
    
    
    json_data["settings"] = {
        {"max_iter", max_iter},
        {"stop_iter_lambda", stop_iter_lambda},
        {"start_input_lambda", start_input_lambda},
        {"start_undriven_lambda", start_undriven_lambda},
        {"seq_mod_prob", seq_mod_prob},
        {"seq_port_prob", seq_port_prob}
    };
    
    for (const auto& entry : commands) {
        json_data["commands"].push_back({
            {"name", entry.cmd->name()},
            {"weight", entry.weight}
        });
    }

    if (profile_enabled) {
        json_data["generation_profile"] = {
            {"targets", profile_targets},
            {"max_counts", profile_max_counts},
            {"max_inputs", profile_max_inputs},
            {"max_outputs", profile_max_outputs},
            {"weights", profile_weights},
            {"priorities", profile_priorities},
            {"counts", netlist.generation_counts()},
            {"structures", nlohmann::json::array()}
        };
        for (const auto& structure : profile_structures) {
            nlohmann::json item = {
                {"type", structure.type},
                {"feedback", structure.feedback}
            };
            if (structure.type == "chain") {
                item["module"] = structure.module;
                item["length"] = structure.length;
                item["data_input"] = structure.data_input;
                item["data_output"] = structure.data_output;
            } else {
                item["lut"] = structure.lut;
                item["ff"] = structure.ff;
                item["value"] = structure.value;
            }
            json_data["generation_profile"]["structures"].push_back(std::move(item));
        }
    }

    auto stats = netlist.get_stats();

    json_data["netlist_stats"] = {
        {"input_nets", stats.input_nets},
        {"output_nets", stats.output_nets},
        {"total_nets", stats.total_nets},
        {"comb_modules", stats.comb_modules},
        {"seq_modules", stats.seq_modules},
        {"total_modules", stats.total_modules}
    };

    std::ofstream json_file(output_prefix + "_stats.json");
    json_file << std::setw(4) << json_data << std::endl;
    json_file.close();
    if (verbose) {
        std::cout << "JSON stats written to: " << output_prefix << ".json\n";
    }
}

Orchestrator::~Orchestrator() {
    for (auto& entry : commands) delete entry.cmd;
}

}
