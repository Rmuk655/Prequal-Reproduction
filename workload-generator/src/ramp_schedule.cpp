#include "ramp_schedule.h"

#include <algorithm>
#include <cctype>
#include <cerrno>
#include <cmath>
#include <cstdlib>
#include <stdexcept>

namespace wg {

  namespace {

    std::string trim(const std::string& s) {
      size_t b = 0, e = s.size();
      while (b < e && std::isspace(static_cast<unsigned char>(s[b]))) ++b;
      while (e > b && std::isspace(static_cast<unsigned char>(s[e - 1]))) --e;
      return s.substr(b, e - b);
    }

    // Parses a whole string as a finite double; false on any trailing junk.
    bool parse_number(const std::string& s, double& out, std::string* rest = nullptr) {
      if (s.empty()) return false;
      const char* begin = s.c_str();
      char* end = nullptr;
      errno = 0;
      double v = std::strtod(begin, &end);
      if (end == begin || errno == ERANGE || !std::isfinite(v)) return false;
      if (rest) {
        *rest = trim(std::string(end));
      } else if (trim(std::string(end)).size() != 0) {
        return false;
      }
      out = v;
      return true;
    }

    clock_utils::Duration to_duration(double seconds) {
      return std::chrono::duration_cast<clock_utils::Duration>(
          std::chrono::duration<double>(seconds));
    }

    double to_seconds(clock_utils::Duration d) {
      return std::chrono::duration<double>(d).count();
    }

    [[noreturn]] void bad_stage(const std::string& stage, const std::string& why) {
      throw std::invalid_argument("ramp schedule: bad stage '" + stage + "': " + why);
    }

    void validate(const RampStage& st, const std::string& label) {
      if (st.duration <= clock_utils::Duration::zero()) bad_stage(label, "duration must be positive");
      if (!(st.start_qps >= 0.0) || !(st.end_qps >= 0.0) ||
          !std::isfinite(st.start_qps) || !std::isfinite(st.end_qps)) {
        bad_stage(label, "rates must be finite and non-negative");
      }
    }

    // "10s" / "500ms" / "2.5" (seconds).
    clock_utils::Duration parse_duration(const std::string& text, const std::string& stage) {
      double v = 0.0;
      std::string unit;
      if (!parse_number(text, v, &unit)) bad_stage(stage, "bad duration '" + text + "'");
      double seconds;
      if (unit.empty() || unit == "s") seconds = v;
      else if (unit == "ms") seconds = v / 1000.0;
      else bad_stage(stage, "unknown duration unit '" + unit + "' (use s or ms)");
      if (!(seconds > 0.0)) bad_stage(stage, "duration must be positive");
      auto d = to_duration(seconds);
      if (d <= clock_utils::Duration::zero()) bad_stage(stage, "duration too small");
      return d;
    }

    double parse_rate(const std::string& text, const std::string& stage) {
      std::string t = trim(text);
      if (!t.empty() && t[0] == '-') bad_stage(stage, "negative rate '" + t + "'");
      double v = 0.0;
      if (!parse_number(t, v)) bad_stage(stage, "bad rate '" + t + "'");
      if (v < 0.0) bad_stage(stage, "negative rate '" + t + "'");
      return v;
    }

    // Position of the '-' separating START-END, skipping a leading sign and
    // exponent signs like "1e-3".
    size_t find_range_dash(const std::string& s) {
      for (size_t i = 1; i < s.size(); ++i) {
        if (s[i] == '-' && s[i - 1] != 'e' && s[i - 1] != 'E') return i;
      }
      return std::string::npos;
    }

  }  // namespace

  RampSchedule::RampSchedule(std::vector<RampStage> stages) {
    for (const auto& st : stages) add_stage(st);
  }

  RampSchedule RampSchedule::parse(const std::string& spec) {
    if (trim(spec).empty()) throw std::invalid_argument("ramp schedule: empty spec");

    RampSchedule out;
    size_t pos = 0;
    while (pos <= spec.size()) {
      size_t comma = spec.find(',', pos);
      if (comma == std::string::npos) comma = spec.size();
      std::string stage = trim(spec.substr(pos, comma - pos));
      pos = comma + 1;
      if (stage.empty()) bad_stage(stage, "empty stage");

      size_t colon = stage.find(':');
      if (colon == std::string::npos) bad_stage(stage, "missing ':' (expected DURATION:QPS)");

      RampStage st;
      st.duration = parse_duration(trim(stage.substr(0, colon)), stage);

      std::string rates = trim(stage.substr(colon + 1));
      if (rates.empty()) bad_stage(stage, "missing rate");
      size_t dash = find_range_dash(rates);
      if (dash == std::string::npos) {
        st.start_qps = st.end_qps = parse_rate(rates, stage);
      } else {
        st.start_qps = parse_rate(rates.substr(0, dash), stage);
        st.end_qps = parse_rate(rates.substr(dash + 1), stage);
      }
      out.add_stage(st);
    }
    return out;
  }

  RampSchedule RampSchedule::constant(double qps, clock_utils::Duration duration) {
    RampSchedule out;
    out.add_stage(RampStage{duration, qps, qps});
    return out;
  }

  void RampSchedule::add_stage(const RampStage& stage) {
    validate(stage, "stage " + std::to_string(stages_.size()));
    stages_.push_back(stage);
  }

  double RampSchedule::rate_at(clock_utils::Duration t) const {
    if (t < clock_utils::Duration::zero()) return 0.0;
    clock_utils::Duration begin = clock_utils::Duration::zero();
    for (const auto& st : stages_) {
      clock_utils::Duration end = begin + st.duration;
      if (t < end) {
        if (st.start_qps == st.end_qps) return st.start_qps;
        double frac = to_seconds(t - begin) / to_seconds(st.duration);
        return st.start_qps + (st.end_qps - st.start_qps) * frac;
      }
      begin = end;
    }
    return 0.0;
  }

  double RampSchedule::rate_at(double t_seconds) const {
    if (!(t_seconds >= 0.0)) return 0.0;
    // Compare in seconds so a t just below the end isn't rounded past it.
    double begin = 0.0;
    for (const auto& st : stages_) {
      double len = to_seconds(st.duration);
      if (t_seconds < begin + len) {
        if (st.start_qps == st.end_qps) return st.start_qps;
        double frac = std::min(1.0, std::max(0.0, (t_seconds - begin) / len));
        return st.start_qps + (st.end_qps - st.start_qps) * frac;
      }
      begin += len;
    }
    return 0.0;
  }

  clock_utils::Duration RampSchedule::total_duration() const {
    clock_utils::Duration total = clock_utils::Duration::zero();
    for (const auto& st : stages_) total += st.duration;
    return total;
  }

  double RampSchedule::total_seconds() const {
    double total = 0.0;
    for (const auto& st : stages_) total += to_seconds(st.duration);
    return total;
  }

  double RampSchedule::max_rate() const {
    double m = 0.0;
    for (const auto& st : stages_) m = std::max({m, st.start_qps, st.end_qps});
    return m;
  }

  double RampSchedule::expected_requests() const {
    double n = 0.0;
    for (const auto& st : stages_) n += to_seconds(st.duration) * 0.5 * (st.start_qps + st.end_qps);
    return n;
  }

}
