#pragma once

#include <map>
#include <random>
#include <string>
#include <thread>
#include <vector>

#include "library.hpp"
#include "netlist.hpp"
#include "commands.hpp"

namespace fuznet {

class Orchestrator {
public:
    Orchestrator(const std::string& lib_yaml    = "hardware/xilinx/cells.yaml",
                 const std::string& config_toml = "config/settings.toml",
                 unsigned           seed        = std::random_device{}(),
                 bool               verbose     = false,
                 bool               animate     = false,
                 bool               json_stats  = false,
                 const std::string& profile     = "");

    void run(const std::string& output_prefix);

    ~Orchestrator();

private:
    void load_config();
    void load_profile();
    void validate_profile_limits() const;
    void json_dump(const std::string& output_prefix) const;

    struct Entry {
        ICommand* cmd;
        double    weight;
    };

    struct StructureSpec {
        std::string type{"chain"};
        std::string module;
        int         length{0};
        std::string data_input{"D"};
        std::string data_output{"Q"};
        bool        feedback{false};
        std::string lut{"LUT2"};
        std::string ff{"FDRE"};
        bool        value{false};
    };

    std::string library_yaml;
    std::string config_toml;
    std::string profile_path;

    unsigned    seed;
    
    std::mt19937_64                 rng;
    Library                         library;
    Netlist                         netlist;
    std::vector<Entry>              commands;
    std::discrete_distribution<int> weight_dist;

    int         max_iter               = 0;
    int         stop_iter_lambda       = 0;
    double      seq_mod_prob           = 0.0;
    double      seq_port_prob          = 0.0;
    int         start_undriven_lambda  = 0;
    int         start_input_lambda     = 0;
    int         profile_max_inputs     = 0;
    int         profile_max_outputs    = 0;
    std::map<std::string, int> profile_targets;
    std::map<std::string, int> profile_max_counts;
    std::map<std::string, int> profile_weights;
    std::map<std::string, int> profile_priorities;
    std::vector<StructureSpec>  profile_structures;
    bool        profile_enabled        = false;
    bool        verbose                = false;
    bool        animate                = false;
    bool        json_stats             = false;
};

}
