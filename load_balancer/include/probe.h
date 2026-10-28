#pragma once
#include <cstdint>

#include "clock.h"

namespace lb {

  // One probe response held in the Prequal probe pool. Lives in its own header
  // because both the pure selection helpers and the pool need it.
  struct Probe {
    int server = -1;                  // server index (into the Router's server vector)
    uint32_t rif = 0;                 // RIF reported by the backend (+1 per reuse, see ProbePool)
    double latency_us = 0.0;          // backend's latency estimate at that RIF
    clock_utils::TimePoint received;  // receipt time (paper: avoids clock skew of send time)
    int uses = 0;                     // times this probe was used for a selection
    bool latency_stale = false;
  };

}
