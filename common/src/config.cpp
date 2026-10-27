#include "config.h"

#include <algorithm>
#include <cctype>
#include <cerrno>
#include <cmath>
#include <cstdlib>
#include <fstream>
#include <stdexcept>

namespace config {

  namespace {

    std::string trim(const std::string& s) {
      size_t b = 0, e = s.size();
      while (b < e && std::isspace(static_cast<unsigned char>(s[b]))) ++b;
      while (e > b && std::isspace(static_cast<unsigned char>(s[e - 1]))) --e;
      return s.substr(b, e - b);
    }

    std::string lower(std::string s) {
      std::transform(s.begin(), s.end(), s.begin(),
                     [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
      return s;
    }

    bool starts_with_dashes(const std::string& s) {
      return s.size() >= 2 && s[0] == '-' && s[1] == '-';
    }

    [[noreturn]] void bad_value(const std::string& key, const std::string& value, const char* what) {
      throw std::runtime_error("config: key '" + key + "' has value '" + value +
                               "', expected " + what);
    }

  }

  std::string Config::normalize_key(const std::string& key) {
    std::string out = trim(key);
    std::replace(out.begin(), out.end(), '-', '_');
    return out;
  }

  void Config::load_file(const std::string& path) {
    std::ifstream in(path);
    if (!in) throw std::runtime_error("config: cannot open file '" + path + "'");

    std::string line;
    int lineno = 0;
    while (std::getline(in, line)) {
      ++lineno;
      size_t hash = line.find('#');
      if (hash != std::string::npos) line.erase(hash);
      line = trim(line);
      if (line.empty()) continue;

      size_t eq = line.find('=');
      if (eq == std::string::npos) {
        throw std::runtime_error("config: " + path + ":" + std::to_string(lineno) +
                                 ": expected 'key = value', got '" + line + "'");
      }
      std::string key = normalize_key(line.substr(0, eq));
      if (key.empty()) {
        throw std::runtime_error("config: " + path + ":" + std::to_string(lineno) +
                                 ": empty key in '" + line + "'");
      }
      file_[key] = trim(line.substr(eq + 1));
    }
  }

  std::vector<std::string> Config::parse_args(int argc, const char* const argv[]) {
    std::vector<std::string> positional;
    for (int i = 1; i < argc; ++i) {
      std::string tok = argv[i] ? argv[i] : "";
      if (!starts_with_dashes(tok) || tok.size() == 2) {
        // Plain token, or a bare "--" which we pass through rather than swallow.
        positional.push_back(tok);
        continue;
      }
      std::string body = tok.substr(2);
      size_t eq = body.find('=');
      if (eq != std::string::npos) {
        cli_[normalize_key(body.substr(0, eq))] = body.substr(eq + 1);
      } else if (i + 1 < argc && argv[i + 1] && !starts_with_dashes(argv[i + 1])) {
        cli_[normalize_key(body)] = argv[++i];
      } else {
        cli_[normalize_key(body)] = "true";   // bare flag
      }
    }
    return positional;
  }

  void Config::set(const std::string& key, const std::string& value) {
    cli_[normalize_key(key)] = value;
  }

  const std::string* Config::find(const std::string& key) const {
    std::string k = normalize_key(key);
    auto it = cli_.find(k);
    if (it != cli_.end()) return &it->second;
    it = file_.find(k);
    if (it != file_.end()) return &it->second;
    return nullptr;
  }

  bool Config::has(const std::string& key) const { return find(key) != nullptr; }

  std::string Config::get_string(const std::string& key, const std::string& def) const {
    const std::string* v = find(key);
    return v ? *v : def;
  }

  int64_t Config::get_int(const std::string& key, int64_t def) const {
    const std::string* v = find(key);
    if (!v) return def;
    std::string s = trim(*v);
    if (s.empty()) bad_value(key, *v, "an integer");
    errno = 0;
    char* end = nullptr;
    long long n = std::strtoll(s.c_str(), &end, 10);
    if (end != s.c_str() + s.size()) bad_value(key, *v, "an integer");
    if (errno == ERANGE) bad_value(key, *v, "an integer in int64 range");
    return static_cast<int64_t>(n);
  }

  double Config::get_double(const std::string& key, double def) const {
    const std::string* v = find(key);
    if (!v) return def;
    std::string s = trim(*v);
    if (s.empty()) bad_value(key, *v, "a number");
    errno = 0;
    char* end = nullptr;
    double d = std::strtod(s.c_str(), &end);
    if (end != s.c_str() + s.size()) bad_value(key, *v, "a number");
    // strtod happily parses "inf"/"nan"; no setting here means anything with
    // those, and they poison later arithmetic (accumulators, casts to size_t).
    if (!std::isfinite(d)) bad_value(key, *v, "a finite number");
    return d;
  }

  bool Config::get_bool(const std::string& key, bool def) const {
    const std::string* v = find(key);
    if (!v) return def;
    std::string s = lower(trim(*v));
    if (s == "true" || s == "1" || s == "yes" || s == "on") return true;
    if (s == "false" || s == "0" || s == "no" || s == "off") return false;
    bad_value(key, *v, "a boolean (true/false, 1/0, yes/no, on/off)");
  }

  std::map<std::string, std::string> Config::values() const {
    std::map<std::string, std::string> out = file_;
    for (const auto& kv : cli_) out[kv.first] = kv.second;
    return out;
  }

  std::vector<transport::Endpoint> parse_endpoints(const std::string& spec) {
    std::vector<transport::Endpoint> out;
    size_t start = 0;
    while (start <= spec.size()) {
      size_t comma = spec.find(',', start);
      if (comma == std::string::npos) comma = spec.size();
      std::string entry = trim(spec.substr(start, comma - start));
      start = comma + 1;
      if (entry.empty()) continue;

      transport::Endpoint ep;
      if (entry[0] == '[') {
        // IPv6 literal: "[addr]:port" (a bare rfind(':') would split inside the address).
        size_t close = entry.find(']');
        if (close == std::string::npos || close + 1 >= entry.size() || entry[close + 1] != ':')
          throw std::runtime_error("config: bad endpoint '" + entry + "', expected [host]:port");
        ep.host = entry.substr(1, close - 1);
        ep.port = entry.substr(close + 2);
      } else {
        size_t colon = entry.rfind(':');
        if (colon == std::string::npos)
          throw std::runtime_error("config: bad endpoint '" + entry + "', expected host:port");
        ep.host = trim(entry.substr(0, colon));
        ep.port = trim(entry.substr(colon + 1));
      }
      if (ep.host.empty() || ep.port.empty())
        throw std::runtime_error("config: bad endpoint '" + entry + "', empty host or port");
      out.push_back(std::move(ep));
    }
    return out;
  }

}
