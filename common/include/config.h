#pragma once
#include <cstdint>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>

#include "transport.h"

/*
 * Key/value configuration from a file and/or the command line.
 *
 * File format: one `key = value` per line. `#` starts a comment (whole line or
 * trailing), blank lines are ignored, keys and values are whitespace-trimmed.
 *
 * CLI format: `--key=value` or `--key value`. A `--flag` followed by another
 * `--option` (or by nothing) is stored as "true". Tokens not starting with
 * `--` are returned as positional arguments.
 *
 * Keys are normalised by turning '-' into '_', so `--cost-mean` on the CLI,
 * `cost_mean = ...` in a file and get_double("cost-mean") all name the same key.
 *
 * Precedence: CLI values always win over file values, regardless of whether
 * load_file() is called before or after parse_args(). set() counts as CLI.
 *
 * Errors: load_file() throws std::runtime_error if the file can't be opened or
 * a non-comment line has no '='. Typed getters throw std::runtime_error naming
 * the key and the offending value when it doesn't parse (e.g. "abc" as int);
 * get_double also rejects "inf" / "nan" (non-finite values).
 *
 * Usage Example
 *
 * #include "config.h"
 *
 * config::Config cfg;
 * cfg.parse_args(argc, argv);
 * if (cfg.has("config")) cfg.load_file(cfg.get_string("config"));
 * double qps = cfg.get_double("qps", 100.0);
 * auto servers = config::parse_endpoints(cfg.get_string("servers"));
 */

namespace config {

  class Config {
   public:
    Config() = default;

    void load_file(const std::string& path);
    // Parses argv[1..argc-1]; returns the positional (non `--`) arguments.
    std::vector<std::string> parse_args(int argc, const char* const argv[]);
    std::vector<std::string> parse_args(int argc, char* argv[]) {
      return parse_args(argc, const_cast<const char* const*>(argv));
    }

    // Programmatic override (same precedence as CLI). Handy in tests.
    void set(const std::string& key, const std::string& value);

    bool has(const std::string& key) const;

    std::string get_string(const std::string& key, const std::string& def = "") const;
    int64_t get_int(const std::string& key, int64_t def) const;      // whole string must parse
    double get_double(const std::string& key, double def) const;     // whole string must parse
    // Accepts true/false, 1/0, yes/no, on/off (case-insensitive).
    bool get_bool(const std::string& key, bool def) const;

    // Merged view (file values overlaid by CLI values), keys normalised.
    std::map<std::string, std::string> values() const;

    // '-' -> '_' (exposed so callers/tests can reason about key names).
    static std::string normalize_key(const std::string& key);

   private:
    // Returns nullptr when absent; CLI map is checked first.
    const std::string* find(const std::string& key) const;

    std::map<std::string, std::string> file_;
    std::map<std::string, std::string> cli_;
  };

  // "h1:p1,h2:p2" -> endpoints. Whitespace around entries is ignored, empty
  // entries are skipped, "[::1]:9000" is accepted for IPv6. Throws
  // std::runtime_error on an entry with no ':' or an empty host/port.
  std::vector<transport::Endpoint> parse_endpoints(const std::string& spec);

}
