#include <CLI/CLI.hpp>
#include <fstream>
#include <iostream>
#include <limits>
#include <random>
#include <stdexcept>

#include "orchestrator.hpp"
#include "reducer.hpp"

int main(int argc, char** argv) {
    try {
        CLI::App app{"Fuznet: netlist fuzzing"};

        std::string lib_cfg      = "hardware/xilinx/cells.yaml";
        std::string settings_cfg = "config/settings.toml";
        std::string hash_file    = "output/seen_netlists.txt";
        std::string out_prefix   = "output/output";
        std::string seed_str     = std::to_string(std::random_device{}());

        std::string json_netlist = "output/output_netlist.json";
        std::string profile_path;
        int         keep_only    = -1;

        bool animate      = false;
        bool verbose      = false;
        bool show_ver     = false;
        bool json_stats   = false;
        bool last_success = false;
        bool reset        = false;


        app.add_option("-l,--lib",     lib_cfg,      "Cell library YAML");
        app.add_option("-s,--seed",    seed_str,     "Random seed (decimal or 0x-prefixed hexadecimal)");
        app.add_flag  ("-v,--verbose", verbose,      "Print chosen options");
        app.add_flag  ("--version",    show_ver,     "Show version");
        app.add_flag  ("-j,--json",    json_stats,   "Write JSON stats");

        app.fallthrough();

        auto generate_mode = app.add_subcommand("generate", "Generate a new netlist");
        generate_mode->add_flag  ("-a,--animate", animate,      "Write DOT after each step");
        generate_mode->add_option("-c,--config",  settings_cfg, "Settings TOML");
        generate_mode->add_option("-o,--output",  out_prefix,   "Output prefix");
        generate_mode->add_option("--profile",    profile_path, "Generation profile TOML");
        
        auto reducer_mode = app.add_subcommand("reduce", "Reduce netlist to a single output net");
        reducer_mode->add_option("-i,--input",     json_netlist, "Input JSON netlist")->required();
        reducer_mode->add_option("--hash-file",    hash_file,    "File to store seen netlists hashes")->required();
        reducer_mode->add_option("-o,--output",    out_prefix,   "Output prefix");
        reducer_mode->add_option("-r,--keep-only", keep_only,    "Keep only this outout net and remove othets");
        reducer_mode->add_flag  ("--last-success", last_success, "Flag if the last reduction iteration was a success");
        reducer_mode->add_flag  ("--reset",        reset,        "Reset the trialed primitives history");


        CLI11_PARSE(app, argc, argv);

        if (show_ver) {
            std::cout << "Fuznet 0.5.3\n";
            return 0;
        }

        if (verbose) {
            std::cout << "lib      : " << lib_cfg      << '\n'
                      << "seed     : " << seed_str     << '\n';
        }

        const auto first_digit = seed_str.find_first_not_of(" \t");
        const bool hex = first_digit != std::string::npos &&
            seed_str.compare(first_digit, 2, "0x") == 0;
        const bool upper_hex = first_digit != std::string::npos &&
            seed_str.compare(first_digit, 2, "0X") == 0;
        std::size_t parsed = 0;
        const auto seed_value = std::stoul(seed_str, &parsed, hex || upper_hex ? 16 : 10);
        if (parsed != seed_str.size() || seed_value > std::numeric_limits<unsigned>::max()) {
            throw std::invalid_argument("Seed must be a 32-bit decimal or 0x-prefixed hexadecimal number");
        }
        unsigned seed = static_cast<unsigned>(seed_value);

        if (*generate_mode) {
            fuznet::Orchestrator orch(lib_cfg, settings_cfg, seed, verbose, animate, json_stats, profile_path);
            orch.run(out_prefix);
        }

        if (*reducer_mode) {
            fuznet::Reducer reducer(lib_cfg, json_netlist, hash_file, seed, json_stats, verbose);
            fuznet::Result result = reducer.reduce(keep_only, last_success, reset);
            reducer.write_outputs(out_prefix);
            
            switch (result) {
                case fuznet::Result::SUCCESS:
                    std::cout << "Reduction successful.\n";
                    return 0;
                case fuznet::Result::FAILURE:
                    std::cout << "Reduction failed.\n";
                    return 1;
                case fuznet::Result::ALREADY_SEEN:
                    std::cout << "Netlist already seen, skipping reduction.\n";
                    return 2;
                case fuznet::Result::NEW_HASH_ADDED:
                    std::cout << "New netlist hash added to the file.\n";
                    return 3;
            }
                
        }

    } catch (const std::exception& e) {
        std::cerr << "Error: " << e.what() << '\n';
        return 1;
    }
    return 0;
}
