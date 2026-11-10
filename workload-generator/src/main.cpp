#include <atomic>
#include <csignal>
#include <cstdlib>
#include <exception>
#include <iostream>
#include <memory>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

#include "config.h"
#include "generator.h"
#include "policy.h"
#include "ramp_schedule.h"
#include "router.h"
#include "transport.h"

/*
 * workload_generator: open-loop client that drives the backends through the
 * client-side load balancer and reports latency percentiles.
 *
 *   workload_generator --servers 127.0.0.1:9001,127.0.0.1:9002 \
 *       --policy prequal --ramp "10s:200,20s:200-800" --out run.csv
 */

namespace {

  const char* kUsage =
      "usage: workload_generator --servers HOST:PORT[,HOST:PORT...] [options]\n"
      "\n"
      "Load:\n"
      "  --ramp SPEC            stages \"DUR:QPS\" or \"DUR:START-END\", e.g. \"10s:100,20s:100-400\"\n"
      "  --qps N                constant rate (used when --ramp is absent)\n"
      "  --duration D           length of the constant-rate run, e.g. 30, 30s, 500ms (default 10s)\n"
      "  --cost-mean X          mean query cost in work units (default 1000)\n"
      "  --cost-sd X            cost standard deviation (default: same as cost-mean)\n"
      "  --seed N               RNG seed for arrivals, costs and the policy (default 1)\n"
      "  --timeout-ms N         per-request timeout (default 2000)\n"
      "  --max-outstanding N    per-server outstanding cap; extra requests are dropped,\n"
      "                         0 = unlimited (default 256)\n"
      "  --out FILE             write one CSV row per request\n"
      "  --start-us N           shared absolute monotonic start (microseconds)\n"
      "  --policy-phases SPEC   timed policies, e.g. \"0:wrr,30:prequal\"\n"
      "  --logical-clients N    independent routing states in this process (default 1)\n"
      "                         --qps/--ramp is the total rate for this process\n"
      "  --logical-client-offset N  first logical client ID (default 0)\n"
      "  --routing-diagnostics BOOL  record selected counts and tie candidates (default false)\n"
      "\n"
      "Load balancer:\n"
      "  --policy NAME          one of: POLICIES (default prequal)\n"
      "  --weights W1,W2,...    static per-server weights for wrr (default all 1)\n"
      "  --q-rif X              hot/cold RIF quantile (default 0.84)\n"
      "  --hcl-inclusive BOOL   >= threshold sensitivity variant (default false: >)\n"
      "  --r-probe X            probes per query (default 3)\n"
      "  --r-remove X           pool removals per query (default 1)\n"
      "  --delta X              reuse-budget slack (default 1)\n"
      "  --pool-size N          probe pool capacity (default 16)\n"
      "  --min-select-size N    fall back to random below this many usable probes\n"
      "                         (default 2, as the paper suggests; 1 = only when empty)\n"
      "  --probe-max-age-ms N   probe expiry (default 1000)\n"
      "  --probe-timeout-ms N   probe reply timeout (default 50)\n"
      "  --probe-add-rtt 0|1    Prequal + RTT: add probe RTT to reported latency (default 0)\n"
      "  --idle-probe-ms N      idle probing interval (default 100)\n"
      "  --ewma-alpha X         latency EWMA weight (default 0.2)\n"
      "  --unhealthy-after N    consecutive errors before a server is skipped (default 3)\n"
      "  --cooldown-ms N        time before an unhealthy server is retried (default 1000)\n"
      "  --wrr-dynamic BOOL     adapt weights; false keeps static weights (default true)\n"
      "  --wrr-weight-mode MODE cpu (paper QPS/normalized CPU, default) or latency (legacy)\n"
      "  --wrr-report-ms X      CPU report interval (default 500); 0 matches Prequal's budget\n"
      "  --control-time-scale X scale internal history/cache/recompute/I/O timers (default 1)\n"
      "  --linear-alpha-us X    positive RIF=1 service cost; calibrate in runner (default 1000)\n"
      "  --linear-lambda X      RIF weight in [0,1] (default .5; calibrated variants differ)\n"
      "  --num-clients N        positive total client count for C3 (default 1)\n"
      "  --c3-beta X            fresh-sample EWMA weight in (0,1] (default 0.5)\n"
      "  --yarp-poll-ms X       fixed poll interval (default 500); 0 matches Prequal's budget\n"
      "                         linear/c3 reuse Prequal's full pool; YARP polls all servers,\n"
      "                         caches total server RIF for 2s, then falls back to random\n"
      "\n"
      "Other:\n"
      "  --config FILE          read `key = value` lines (same keys, '-' or '_'); CLI wins\n"
      "  --help                 show this message\n";

  // Every key this binary understands; anything else gets a warning (it may be
  // meant for another component sharing the config file, so it isn't fatal).
  const std::set<std::string> kKnownKeys = {
      "config", "help", "servers", "weights", "policy", "ramp", "qps", "duration",
      "cost_mean", "cost_sd", "seed", "out", "timeout_ms", "max_outstanding",
      "q_rif", "r_probe", "r_remove", "delta", "pool_size", "min_select_size", "probe_max_age_ms",
      "probe_timeout_ms", "probe_add_rtt", "idle_probe_ms", "ewma_alpha", "unhealthy_after",
      "cooldown_ms", "wrr_dynamic", "wrr_weight_mode", "start_us", "policy_phases",
      "linear_alpha_us", "linear_lambda", "num_clients", "c3_beta", "yarp_poll_ms",
      "logical_clients", "logical_client_offset", "routing_diagnostics",
      "hcl_inclusive",
      "wrr_report_ms",
      "control_time_scale",
  };

  std::string usage() {
    std::string text = kUsage;
    std::string names;
    for (const auto& n : lb::policy_names()) names += (names.empty() ? "" : ", ") + n;
    auto pos = text.find("POLICIES");
    if (pos != std::string::npos) text.replace(pos, 8, names);
    return text;
  }

  // Signal handler -> generator. A lock-free atomic store is async-signal-safe.
  std::atomic<wg::Generator*> g_generator{nullptr};

  extern "C" void on_signal(int) {
    if (wg::Generator* g = g_generator.load()) g->request_stop();
  }

  void install_signal_handlers() {
    struct sigaction sa {};
    sa.sa_handler = on_signal;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = SA_RESETHAND;   // a second Ctrl-C kills the process outright
    sigaction(SIGINT, &sa, nullptr);
    sigaction(SIGTERM, &sa, nullptr);
  }

  std::vector<double> parse_weights(const std::string& spec, size_t n) {
    std::vector<double> out;
    std::stringstream ss(spec);
    std::string item;
    while (std::getline(ss, item, ',')) {
      config::Config tmp;   // reuse Config's strict number parsing
      tmp.set("w", item);
      double w = tmp.get_double("w", 0.0);
      if (!(w > 0.0)) throw std::runtime_error("weights: '" + item + "' must be a positive number");
      out.push_back(w);
    }
    if (out.size() != n) {
      throw std::runtime_error("weights: got " + std::to_string(out.size()) + " values for " +
                               std::to_string(n) + " servers");
    }
    return out;
  }

  struct Options {
    std::vector<lb::ServerInfo> servers;
    lb::RouterConfig router;
    wg::GeneratorConfig gen;
    int logical_clients = 1;
  };

  // Throws std::exception with a user-facing message on any bad input.
  Options build_options(const config::Config& cfg) {
    Options o;

    if (!cfg.has("servers") || cfg.get_string("servers").empty()) {
      throw std::runtime_error("--servers is required");
    }
    auto endpoints = config::parse_endpoints(cfg.get_string("servers"));
    if (endpoints.empty()) throw std::runtime_error("--servers lists no endpoints");
    std::vector<double> weights(endpoints.size(), 1.0);
    if (cfg.has("weights")) weights = parse_weights(cfg.get_string("weights"), endpoints.size());
    for (size_t i = 0; i < endpoints.size(); ++i) {
      o.servers.push_back(lb::ServerInfo{static_cast<int>(i), endpoints[i], weights[i]});
    }

    o.router = lb::from_config(cfg);
    bool known_policy = false;
    for (const auto& n : lb::policy_names()) known_policy |= (n == o.router.policy);
    if (!known_policy) throw std::runtime_error("unknown policy '" + o.router.policy + "'");

    if (cfg.has("ramp")) {
      if (cfg.has("qps")) std::cerr << "warning: --ramp given; ignoring --qps/--duration\n";
      o.gen.schedule = wg::RampSchedule::parse(cfg.get_string("ramp"));
    } else if (cfg.has("qps")) {
      double qps = cfg.get_double("qps", 0.0);
      if (!(qps >= 0.0)) throw std::runtime_error("--qps must be non-negative");
      // Reuse the ramp parser so --duration accepts the same units as --ramp.
      std::string dur = cfg.get_string("duration", "10s");
      o.gen.schedule = wg::RampSchedule::parse(dur + ":" + cfg.get_string("qps"));
    } else {
      throw std::runtime_error("need --ramp SPEC or --qps N");
    }

    o.gen.cost_mean = cfg.get_double("cost_mean", 1000.0);
    o.gen.cost_sd = cfg.get_double("cost_sd", o.gen.cost_mean);
    if (!(o.gen.cost_mean > 0.0)) throw std::runtime_error("--cost-mean must be positive");
    if (!(o.gen.cost_sd >= 0.0)) throw std::runtime_error("--cost-sd must be non-negative");

    int64_t seed = cfg.get_int("seed", 1);
    o.gen.seed = static_cast<uint64_t>(seed);

    int64_t timeout_ms = cfg.get_int("timeout_ms", 2000);
    // Upper bound keeps `now + request_timeout` far from Duration overflow.
    if (timeout_ms <= 0 || timeout_ms > 24LL * 3600 * 1000)
      throw std::runtime_error("--timeout-ms must be in [1, 86400000] (1 day)");
    o.gen.request_timeout = std::chrono::milliseconds(timeout_ms);

    int64_t cap = cfg.get_int("max_outstanding", 256);
    if (cap < 0 || cap > 1000000000) throw std::runtime_error("--max-outstanding out of range");
    o.gen.max_outstanding_per_server = static_cast<int>(cap);

    o.gen.out_csv = cfg.get_string("out", "");
    const int64_t count = cfg.get_int("logical_clients", 1);
    const int64_t offset = cfg.get_int("logical_client_offset", 0);
    if (count < 1 || count > 10000 || offset < 0 || offset > 1000000 - count)
      throw std::runtime_error("invalid logical client count/offset");
    o.logical_clients = static_cast<int>(count);
    o.gen.logical_client_offset = static_cast<int>(offset);
    o.gen.routing_diagnostics = cfg.get_bool("routing_diagnostics", false);
    o.gen.start_us = cfg.get_int("start_us", 0);
    if (o.gen.start_us < 0 || o.gen.start_us > INT64_MAX / 1000)
      throw std::runtime_error("--start-us out of range");
    if (cfg.has("policy_phases")) {
      std::stringstream phases(cfg.get_string("policy_phases"));
      std::string item;
      double previous = -1;
      while (std::getline(phases, item, ',')) {
        auto colon = item.find(':');
        if (colon == std::string::npos) throw std::runtime_error("invalid --policy-phases");
        config::Config phase;
        phase.set("start", item.substr(0, colon));
        double at = phase.get_double("start", -1);
        std::string policy = item.substr(colon + 1);
        bool valid = false;
        for (const auto& name : lb::policy_names()) valid |= name == policy;
        if (!valid || at < 0 || at <= previous || at >= o.gen.schedule.total_seconds())
          throw std::runtime_error("invalid policy name/time in --policy-phases");
        if (o.gen.policy_phases.empty() && at != 0)
          throw std::runtime_error("--policy-phases must begin at zero");
        o.gen.policy_phases.push_back({at, policy});
        previous = at;
      }
      if (o.gen.policy_phases.empty()) throw std::runtime_error("empty --policy-phases");
    }
    return o;
  }

}  // namespace

int main(int argc, char* argv[]) {
  config::Config cfg;
  Options opts;
  try {
    std::vector<std::string> positional = cfg.parse_args(argc, argv);
    for (const auto& p : positional) {
      if (p == "-h" || p == "help") {
        std::cout << usage();
        return 0;
      }
    }
    if (cfg.get_bool("help", false)) {
      std::cout << usage();
      return 0;
    }
    if (!positional.empty()) throw std::runtime_error("unexpected argument '" + positional[0] + "'");
    if (cfg.has("config")) cfg.load_file(cfg.get_string("config"));

    for (const auto& kv : cfg.values()) {
      if (!kKnownKeys.count(kv.first)) std::cerr << "warning: unknown option '" << kv.first << "'\n";
    }
    opts = build_options(cfg);
  } catch (const std::exception& e) {
    std::cerr << "workload_generator: " << e.what() << "\n(run with --help for usage)\n";
    return 2;
  }

  std::shared_ptr<transport::Transport> transport = transport::make_tcp();
  std::vector<std::unique_ptr<lb::Router>> owned_routers;
  std::vector<lb::Router*> routers;
  try {
    for (int i = 0; i < opts.logical_clients; ++i) {
      auto config = opts.router;
      config.seed += 7919 * static_cast<uint64_t>(i);
      config.probe.seed = config.seed;
      owned_routers.push_back(std::make_unique<lb::Router>(opts.servers, config, transport));
      routers.push_back(owned_routers.back().get());
    }
  } catch (const std::exception& e) {
    std::cerr << "workload_generator: " << e.what() << "\n";
    return 2;
  }

  std::cout << "policy=" << routers.front()->policy_name() << " servers=" << opts.servers.size()
            << " logical_clients=" << opts.logical_clients
            << " duration=" << opts.gen.schedule.total_seconds() << "s"
            << " expected_requests=" << static_cast<uint64_t>(opts.gen.schedule.expected_requests())
            << " cost_mean=" << opts.gen.cost_mean << " cost_sd=" << opts.gen.cost_sd
            << " seed=" << opts.gen.seed << "\n" << std::flush;

  int rc = 0;
  try {
    wg::Generator gen(opts.gen, routers, transport);
    for (auto* router : routers) router->start();
    g_generator.store(&gen);
    install_signal_handlers();
    wg::Summary s = gen.run();
    g_generator.store(nullptr);
    std::cerr << "workload_generator: stopping routing workers" << std::endl;
    lb::ProbeStats probes, telemetry;
    for (auto* router : routers) {
      router->stop();
      const auto stats = router->probe_stats();
      probes.sent += stats.sent;
      probes.received += stats.received;
      probes.failed += stats.failed;
      const auto reports = router->telemetry_stats();
      telemetry.sent += reports.sent;
      telemetry.received += reports.received;
      telemetry.failed += reports.failed;
    }
    std::cerr << "workload_generator: routing workers stopped" << std::endl;
    s.probes_sent = probes.sent;
    wg::print_summary(std::cout, s);
    std::cout << "probe_replies received=" << probes.received << " failed=" << probes.failed << "\n";
    std::cout << "telemetry sent=" << telemetry.sent << " received=" << telemetry.received
              << " failed=" << telemetry.failed << "\n";
  } catch (const std::exception& e) {
    g_generator.store(nullptr);
    std::cerr << "workload_generator: run failed: " << e.what() << "\n";
    rc = 1;
  }
  for (auto* router : routers) router->stop();
  return rc;
}
