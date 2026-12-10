#pragma once

#include "library.hpp"
#include "module.hpp"

#include <cassert>
#include <cmath>
#include <memory>
#include <random>
#include <set>
#include <map>
#include <functional>
#include <vector>
#include <nlohmann/json.hpp>

using Id = std::size_t;

struct Port;
struct Module;

struct PortBit {
    Port* port{nullptr};
    int   bit{0};
    bool operator==(const PortBit& other) const {
        return port == other.port && bit == other.bit;
    }
};

struct Net {
    Id                   id;
    std::string          name;
    NetType              net_type{NetType::LOGIC};
    PortBit              driver;
    std::vector<PortBit> sinks;

    std::string lable(int width = 0) const;

    void add_sink   (Port* p, int b) { sinks.push_back(PortBit{p, b}); }
    void remove_sink(PortBit p);
};

struct Port {
    const PortSpec&         spec;
    Module*                 parent{nullptr};
    std::vector<Net*>       nets; 
    int                     width{1};
    NetType                 net_type;

    Port(const PortSpec& s, Module* m) : spec{s}, parent{m}, nets(s.width, nullptr), width(s.width), net_type{s.net_type} {
        assert(m && s.width > 0);
    };

    bool is_input () const { return spec.port_dir == PortDir::INPUT; }
    bool is_output() const { return spec.port_dir == PortDir::OUTPUT; }
};

struct Module {
    Id                                           id;
    const ModuleSpec&                            spec;
    std::vector<std::unique_ptr<Port>>           inputs;
    std::vector<std::unique_ptr<Port>>           outputs;
    std::map<Port*, std::set<Port*>>             seq_conns;
    std::map<std::string, std::string>           param_values;

    Module(Id id_, const ModuleSpec& ms, std::mt19937_64& rng);
    Port* get_input(const std::string& name); 
    std::string lable(int width = 0) const;
    bool is_buffer() const;
};

struct NetlistStats {
    int input_nets      = 0;
    int output_nets     = 0;
    int total_nets      = 0;
    int comb_modules    = 0;
    int seq_modules     = 0;
    int total_modules   = 0;
};

class Netlist {
public:
    Netlist(Library& lib, std::mt19937_64& rng);
    ~Netlist();

    void add_initial_nets();
    void add_random_module();
    void set_generation_profile(const std::map<std::string, int>& targets,
                                const std::map<std::string, int>& max_counts);
    bool generation_profile_enabled() const { return profile_enabled; }
    bool generation_profile_complete() const;
    std::map<std::string, int> generation_counts() const;
    void fill_generation_targets();
    void add_chain(const std::string& module_name, int length,
                   const std::string& data_input = "D",
                   const std::string& data_output = "Q",
                   bool feedback = false);
    void add_constant_lut_ff(const std::string& lut_name = "LUT2",
                             const std::string& ff_name = "FDRE",
                             bool value = false);
    void add_external_nets(size_t number = 1);
    void add_undriven_nets(NetType type = NetType::LOGIC, size_t number = 1);
    void drive_undriven_nets(double seq_mod_prob = 0.5, double seq_port_prob = 0.5, bool limit_to_one = false, NetType type = NetType::LOGIC);
    void buffer_unconnected_outputs();
    void ensure_observable_output();

    void remove_other_nets(const int& output_id);
    int  remove_random_module(std::function<bool(const Module*)> filter = nullptr);
    void remove_duplicate_outputs();
    void remove_input_output_chains();

    int get_fingerprint() const;

    void emit_verilog(std::ostream& os, const std::string& top_name = "top") const;
    void emit_dotfile(std::ostream& os, const std::string& top_name = "top") const;

    nlohmann::json  json() const;
    void            load_from_json(const nlohmann::json& json_netlist);

    void print(bool only_stats = true) const;
    NetlistStats get_stats() const;
    
private:
    void          add_buffer(Net* net, const ModuleSpec& buffer, bool create_output = true);
    Net*          get_random_net(std::function<bool(const Net*)> filter = nullptr) const;
    Net*          get_constant_net(char bit);
    Net*          make_net(NetType type, const std::string& name = "", int id = -1);
    std::set<int> get_combinational_group(Port* input_port, bool stop_at_seq = true) const;
    Module*       make_module(const ModuleSpec& ms, bool connect_random = true, int id = -1);
    void          connect_module_inputs(Module* module,
                                        const std::map<std::string, Net*>& overrides =
                                            std::map<std::string, Net*>{});
    void          create_module_outputs(Module* module);
    bool          module_allowed(const ModuleSpec& ms) const;
    int           module_count(const std::string& name) const;

    int  get_next_id() { return id_counter++; }
    int  id_width() const { return static_cast<int>(std::log10(id_counter)) + 1; }
    Net* get_net(int id);

    std::vector<std::unique_ptr<Module>> modules;
    std::vector<std::unique_ptr<Net>>    nets;

    Library&                    lib;
    std::mt19937_64&            rng;
    int                         id_counter{1};

    bool                        profile_enabled{false};
    std::map<std::string, int>  profile_targets;
    std::map<std::string, int>  profile_max_counts;
};
