// config::Config (file + CLI parsing, typed getters, precedence),
// parse_endpoints, and lb::from_config's key mapping.
#include <chrono>
#include <cstdio>
#include <fstream>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>

#include <unistd.h>

#include "config.h"
#include "router.h"
#include "test_harness.h"

namespace {

  // Writes `content` to a fresh temp file, removed when this goes out of scope.
  struct TempFile {
    std::string path;
    explicit TempFile(const std::string& content) {
      char tmpl[] = "/tmp/mini_prequal_cfg_XXXXXX";
      int fd = ::mkstemp(tmpl);
      if (fd >= 0) ::close(fd);
      path = tmpl;
      std::ofstream out(path);
      out << content;
    }
    ~TempFile() { std::remove(path.c_str()); }
  };

  std::vector<std::string> parse(config::Config& cfg, std::vector<const char*> args) {
    args.insert(args.begin(), "prog");
    return cfg.parse_args(static_cast<int>(args.size()), args.data());
  }

}

TEST(file_parsing_comments_and_trim) {
  TempFile f(
      "# full-line comment\n"
      "\n"
      "   policy   =   prequal   \n"
      "q_rif=0.5\n"
      "pool_size = 32   # trailing comment\n"
      "\t\n"
      "name = hello world\n");
  config::Config cfg;
  cfg.load_file(f.path);
  CHECK_EQ(cfg.get_string("policy"), std::string("prequal"));
  CHECK_NEAR(cfg.get_double("q_rif", 0), 0.5, 1e-12);
  CHECK_EQ(cfg.get_int("pool_size", 0), 32);
  CHECK_EQ(cfg.get_string("name"), std::string("hello world"));
  CHECK(!cfg.has("missing"));
}

TEST(file_errors_throw) {
  config::Config cfg;
  CHECK_THROWS(cfg.load_file("/nonexistent/dir/mini_prequal.conf"));
  TempFile f("good = 1\nthis line has no equals sign\n");
  config::Config cfg2;
  CHECK_THROWS(cfg2.load_file(f.path));
}

TEST(cli_forms_and_positionals) {
  config::Config cfg;
  std::vector<std::string> pos =
      parse(cfg, {"--policy=random", "--qps", "250", "input.txt", "--verbose", "--seed=7",
                  "--dry-run"});
  CHECK_EQ(cfg.get_string("policy"), std::string("random"));
  CHECK_EQ(cfg.get_int("qps", 0), 250);
  CHECK_EQ(cfg.get_int("seed", 0), 7);
  // A flag followed by another --option, or by nothing, is "true".
  CHECK(cfg.get_bool("verbose", false));
  CHECK(cfg.get_bool("dry_run", false));
  REQUIRE(pos.size() == 1u);
  CHECK_EQ(pos[0], std::string("input.txt"));
}

TEST(cli_value_containing_equals) {
  config::Config cfg;
  parse(cfg, {"--ramp=10s:100,5s:100-200", "--expr=a=b"});
  CHECK_EQ(cfg.get_string("ramp"), std::string("10s:100,5s:100-200"));
  CHECK_EQ(cfg.get_string("expr"), std::string("a=b"));
}

TEST(dash_and_underscore_are_the_same_key) {
  CHECK_EQ(config::Config::normalize_key("cost-mean"), std::string("cost_mean"));
  CHECK_EQ(config::Config::normalize_key("a-b-c"), std::string("a_b_c"));
  CHECK_EQ(config::Config::normalize_key("plain"), std::string("plain"));

  config::Config cfg;
  parse(cfg, {"--cost-mean", "1500"});
  CHECK(cfg.has("cost_mean"));
  CHECK(cfg.has("cost-mean"));
  CHECK_NEAR(cfg.get_double("cost_mean", 0), 1500.0, 1e-9);

  TempFile f("probe_timeout_ms = 20\n");
  cfg.load_file(f.path);
  CHECK_EQ(cfg.get_int("probe-timeout-ms", 0), 20);
}

TEST(cli_overrides_file_in_either_order) {
  TempFile f("policy = wrr\nqps = 10\nseed = 3\n");

  config::Config a;
  a.load_file(f.path);
  parse(a, {"--policy", "random"});
  CHECK_EQ(a.get_string("policy"), std::string("random"));
  CHECK_EQ(a.get_int("qps", 0), 10);

  config::Config b;
  parse(b, {"--policy=random"});
  b.load_file(f.path);
  CHECK_EQ(b.get_string("policy"), std::string("random"));
  CHECK_EQ(b.get_int("seed", 0), 3);

  // set() has CLI precedence too.
  config::Config c;
  c.set("qps", "99");
  c.load_file(f.path);
  CHECK_EQ(c.get_int("qps", 0), 99);

  std::map<std::string, std::string> v = a.values();
  CHECK_EQ(v["policy"], std::string("random"));
  CHECK_EQ(v["qps"], std::string("10"));
  CHECK_EQ(v["seed"], std::string("3"));
}

TEST(typed_getters_defaults_and_errors) {
  config::Config cfg;
  CHECK_EQ(cfg.get_string("x", "dflt"), std::string("dflt"));
  CHECK_EQ(cfg.get_int("x", -5), -5);
  CHECK_NEAR(cfg.get_double("x", 2.5), 2.5, 0);
  CHECK(cfg.get_bool("x", true));
  CHECK(!cfg.get_bool("x", false));

  cfg.set("neg", "-42");
  cfg.set("big", "10000000000");
  cfg.set("dbl", "1e-3");
  cfg.set("word", "abc");
  cfg.set("trail", "12x");
  cfg.set("frac", "1.5");
  CHECK_EQ(cfg.get_int("neg", 0), -42);
  CHECK_EQ(cfg.get_int("big", 0), 10000000000LL);
  CHECK_NEAR(cfg.get_double("dbl", 0), 0.001, 1e-15);
  CHECK_NEAR(cfg.get_double("neg", 0), -42.0, 0);
  CHECK_THROWS(cfg.get_int("word", 0));
  CHECK_THROWS(cfg.get_int("trail", 0));
  CHECK_THROWS(cfg.get_int("frac", 0));
  CHECK_THROWS(cfg.get_double("word", 0));
  CHECK_THROWS(cfg.get_double("trail", 0));

  // The error names the key so a user can find the typo.
  try {
    cfg.get_int("word", 0);
    CHECK(false);
  } catch (const std::runtime_error& e) {
    CHECK(std::string(e.what()).find("word") != std::string::npos);
  }
}

TEST(get_bool_spellings) {
  config::Config cfg;
  const char* yes[] = {"true", "TRUE", "1", "yes", "Yes", "on", "ON"};
  const char* no[] = {"false", "False", "0", "no", "NO", "off", "Off"};
  for (const char* s : yes) {
    cfg.set("b", s);
    CHECK(cfg.get_bool("b", false));
  }
  for (const char* s : no) {
    cfg.set("b", s);
    CHECK(!cfg.get_bool("b", true));
  }
  cfg.set("b", "maybe");
  CHECK_THROWS(cfg.get_bool("b", false));
}

TEST(parse_endpoints_basic) {
  std::vector<transport::Endpoint> eps = config::parse_endpoints("h1:9000,10.0.0.2:9001");
  REQUIRE(eps.size() == 2u);
  CHECK_EQ(eps[0].host, std::string("h1"));
  CHECK_EQ(eps[0].port, std::string("9000"));
  CHECK_EQ(eps[1].host, std::string("10.0.0.2"));
  CHECK_EQ(eps[1].port, std::string("9001"));

  eps = config::parse_endpoints("  a:1 , ,b:2,  ");
  REQUIRE(eps.size() == 2u);
  CHECK_EQ(eps[0].host, std::string("a"));
  CHECK_EQ(eps[1].port, std::string("2"));

  CHECK(config::parse_endpoints("").empty());
}

TEST(parse_endpoints_ipv6) {
  std::vector<transport::Endpoint> eps = config::parse_endpoints("[::1]:9000,localhost:80");
  REQUIRE(eps.size() == 2u);
  // Brackets are URL syntax only; getaddrinfo wants the bare address.
  CHECK_EQ(eps[0].host, std::string("::1"));
  CHECK_EQ(eps[0].port, std::string("9000"));
  CHECK_EQ(eps[1].host, std::string("localhost"));
}

TEST(parse_endpoints_errors) {
  CHECK_THROWS(config::parse_endpoints("nohost"));
  CHECK_THROWS(config::parse_endpoints(":9000"));
  CHECK_THROWS(config::parse_endpoints("host:"));
  CHECK_THROWS(config::parse_endpoints("a:1,bad"));
}

TEST(router_from_config_defaults) {
  config::Config cfg;
  lb::RouterConfig rc = lb::from_config(cfg);
  CHECK_EQ(rc.policy, std::string("prequal"));
  CHECK_NEAR(rc.pool.q_rif, 0.84, 1e-12);
  CHECK_NEAR(rc.pool.r_probe, 3.0, 1e-12);
  CHECK_NEAR(rc.probe.r_probe, 3.0, 1e-12);
  CHECK_NEAR(rc.pool.r_remove, 1.0, 1e-12);
  CHECK_NEAR(rc.pool.delta, 1.0, 1e-12);
  CHECK_EQ(rc.pool.max_size, 16u);
  CHECK(rc.pool.max_age == std::chrono::milliseconds(1000));
  CHECK(rc.probe.probe_timeout == std::chrono::milliseconds(50));
  CHECK(rc.probe.idle_probe_interval == std::chrono::milliseconds(100));
  CHECK_EQ(rc.seed, 1u);
  CHECK_NEAR(rc.ewma_alpha, 0.2, 1e-12);
  CHECK_EQ(rc.unhealthy_after, 3);
  CHECK(rc.cooldown == std::chrono::milliseconds(1000));
  CHECK(rc.wrr_dynamic);
}

TEST(router_from_config_keys) {
  config::Config cfg;
  const char* args[] = {"prog", "--policy=ll_po2c", "--q-rif=0.5", "--r_probe=2.5",
                        "--r_remove=0.5", "--delta=2", "--pool_size=8",
                        "--probe_max_age_ms=250", "--probe_timeout_ms=20", "--idle_probe_ms=40",
                        "--seed=99", "--ewma_alpha=0.3", "--unhealthy_after=5",
                        "--cooldown_ms=300", "--wrr_dynamic=false"};
  cfg.parse_args(static_cast<int>(sizeof(args) / sizeof(args[0])), args);
  lb::RouterConfig rc = lb::from_config(cfg);
  CHECK_EQ(rc.policy, std::string("ll_po2c"));
  CHECK_NEAR(rc.pool.q_rif, 0.5, 1e-12);
  CHECK_NEAR(rc.pool.r_probe, 2.5, 1e-12);
  CHECK_NEAR(rc.probe.r_probe, 2.5, 1e-12);
  CHECK_NEAR(rc.pool.r_remove, 0.5, 1e-12);
  CHECK_NEAR(rc.pool.delta, 2.0, 1e-12);
  CHECK_EQ(rc.pool.max_size, 8u);
  CHECK(rc.pool.max_age == std::chrono::milliseconds(250));
  CHECK(rc.probe.probe_timeout == std::chrono::milliseconds(20));
  CHECK(rc.probe.idle_probe_interval == std::chrono::milliseconds(40));
  CHECK_EQ(rc.seed, 99u);
  CHECK_EQ(rc.probe.seed, 99u);
  CHECK_NEAR(rc.ewma_alpha, 0.3, 1e-12);
  CHECK_EQ(rc.unhealthy_after, 5);
  CHECK(rc.cooldown == std::chrono::milliseconds(300));
  CHECK(!rc.wrr_dynamic);
}

TEST(router_from_config_bad_number_throws) {
  config::Config cfg;
  cfg.set("q_rif", "high");
  CHECK_THROWS(lb::from_config(cfg));
}

TEST(router_wrr_weight_mode) {
  config::Config cfg;
  cfg.set("wrr_weight_mode", "latency");
  CHECK_EQ(lb::from_config(cfg).wrr_weight_mode, std::string("latency"));
  cfg.set("wrr_weight_mode", "cpu");
  CHECK_EQ(lb::from_config(cfg).wrr_weight_mode, std::string("cpu"));
  cfg.set("wrr_weight_mode", "other");
  CHECK_THROWS(lb::from_config(cfg));
}

TEST(router_linear_and_c3_cli_keys) {
  config::Config cfg;
  const char* args[] = {"prog", "--linear-alpha-us=321.5", "--num-clients=10",
                       "--c3-beta=.25", "--linear-lambda=.1"};
  cfg.parse_args(5, args);
  auto rc = lb::from_config(cfg);
  CHECK_NEAR(rc.linear_alpha_us, 321.5, 1e-12);
  CHECK_NEAR(rc.linear_lambda, .1, 1e-12);
  CHECK_EQ(rc.num_clients, 10);
  CHECK_NEAR(rc.c3_beta, .25, 1e-12);
  for (const auto& pair : std::vector<std::pair<std::string, std::string>>{
           {"linear_alpha_us", "0"}, {"linear_alpha_us", "-1"}, {"linear_alpha_us", "nan"},
           {"linear_lambda", "-.1"}, {"linear_lambda", "1.1"}, {"linear_lambda", "nan"},
           {"num_clients", "0"}, {"num_clients", "-1"}, {"num_clients", "2147483648"},
           {"num_clients", "1.5"}, {"c3_beta", "0"}, {"c3_beta", "1.1"}, {"c3_beta", "inf"}}) {
    config::Config bad;
    bad.set(pair.first, pair.second);
    CHECK_THROWS(lb::from_config(bad));
  }
}

TEST(get_double_rejects_non_finite) {
  config::Config cfg;
  cfg.set("a", "inf");
  cfg.set("b", "-infinity");
  cfg.set("c", "nan");
  cfg.set("d", "1e400");   // overflows to inf
  cfg.set("ok", "1e300");
  CHECK_THROWS(cfg.get_double("a", 0));
  CHECK_THROWS(cfg.get_double("b", 0));
  CHECK_THROWS(cfg.get_double("c", 0));
  CHECK_THROWS(cfg.get_double("d", 0));
  CHECK_NEAR(cfg.get_double("ok", 0), 1e300, 1e290);
}

TEST(router_from_config_range_checks) {
  // Regression: huge rates and millisecond values used to pass validation and
  // overflow later (size_t casts, ns Durations).
  auto throws_with = [](const char* key, const char* value) {
    config::Config cfg;
    cfg.set(key, value);
    bool threw = false;
    try {
      lb::from_config(cfg);
    } catch (const std::exception&) {
      threw = true;
    }
    if (!threw) std::fprintf(stderr, "    %s=%s was accepted\n", key, value);
    return threw;
  };
  CHECK(throws_with("r_probe", "1e300"));
  CHECK(throws_with("r_probe", "inf"));
  CHECK(throws_with("r_remove", "5000"));
  CHECK(throws_with("delta", "-1"));
  CHECK(throws_with("probe_max_age_ms", "99999999999"));
  CHECK(throws_with("probe_timeout_ms", "99999999999"));
  CHECK(throws_with("cooldown_ms", "99999999999"));
  CHECK(throws_with("idle_probe_ms", "99999999999"));
  CHECK(throws_with("pool_size", "0"));
  CHECK(throws_with("min_select_size", "0"));

  config::Config ok;
  ok.set("r_probe", "1000");
  ok.set("probe_timeout_ms", "86400000");
  ok.set("min_select_size", "1");
  lb::RouterConfig rc = lb::from_config(ok);
  CHECK_NEAR(rc.probe.r_probe, 1000, 0);
  CHECK_EQ(rc.pool.min_select_size, 1u);
  CHECK_EQ(lb::from_config(config::Config{}).pool.min_select_size, 2u);   // paper default
}
