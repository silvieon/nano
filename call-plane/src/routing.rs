//! Durable-object placement.
//!
//! Like a Cloudflare Durable Object, every object key (a printer ID, a
//! workspace, a remote host, ...) is owned by exactly one daemon instance at
//! a time. Ownership is computed with rendezvous (highest-random-weight)
//! hashing over the service's replica endpoints:
//!
//! * deterministic — every runtime replica computes the same owner with no
//!   coordination;
//! * stable — scaling N → N+1 replicas moves only ~1/(N+1) of the keys;
//! * single owner — an unreachable owner is retried, never silently
//!   replaced, so per-object state and serialization are never split.
//!
//! The hash is FNV-1a + a splitmix64 finalizer: fixed, platform independent,
//! and stable across Rust releases (unlike `DefaultHasher`).

fn fnv1a(bytes: &[u8], seed: u64) -> u64 {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325 ^ seed;
    for b in bytes {
        h ^= *b as u64;
        h = h.wrapping_mul(0x0000_0100_0000_01b3);
    }
    h
}

fn mix(mut z: u64) -> u64 {
    z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    z ^ (z >> 31)
}

pub fn weight(object_key: &str, endpoint: &str) -> u64 {
    let k = fnv1a(object_key.as_bytes(), 0);
    let e = fnv1a(endpoint.as_bytes(), 0x9e37_79b9_7f4a_7c15);
    mix(k ^ e.rotate_left(17))
}

/// Pick the owning endpoint for `object_key`. Returns `None` if empty.
pub fn owner<'a>(object_key: &str, endpoints: &'a [String]) -> Option<&'a String> {
    endpoints.iter().max_by(|a, b| {
        weight(object_key, a)
            .cmp(&weight(object_key, b))
            .then_with(|| b.cmp(a)) // deterministic tie-break
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn eps(n: usize) -> Vec<String> {
        (0..n)
            .map(|i| format!("http://nano-fs-{i}.nano-fs.nano.svc.cluster.local:50060"))
            .collect()
    }

    #[test]
    fn same_key_always_routes_to_same_owner() {
        let e = eps(5);
        for key in ["printer-a", "printer-b", "", "workspace:/x"] {
            let first = owner(key, &e).unwrap();
            for _ in 0..10 {
                assert_eq!(owner(key, &e).unwrap(), first);
            }
            // Order of the endpoint list must not matter.
            let mut rev = e.clone();
            rev.reverse();
            assert_eq!(owner(key, &rev).unwrap(), first);
        }
    }

    #[test]
    fn keys_spread_across_replicas() {
        let e = eps(4);
        let mut counts: HashMap<&String, usize> = HashMap::new();
        for i in 0..4000 {
            *counts
                .entry(owner(&format!("key-{i}"), &e).unwrap())
                .or_default() += 1;
        }
        assert_eq!(counts.len(), 4);
        for (_, c) in counts {
            assert!((700..1300).contains(&c), "unbalanced: {c}");
        }
    }

    #[test]
    fn scaling_up_moves_only_a_fraction_of_keys() {
        let (before, after) = (eps(4), eps(5));
        let moved = (0..5000)
            .filter(|i| {
                let k = format!("obj-{i}");
                owner(&k, &before) != owner(&k, &after)
            })
            .count();
        // Ideal is 1/5 = 20%; allow slack.
        assert!(moved < 1400, "moved {moved} of 5000");
        // Every moved key must have moved to the new replica.
        for i in 0..5000 {
            let k = format!("obj-{i}");
            if owner(&k, &before) != owner(&k, &after) {
                assert_eq!(owner(&k, &after).unwrap(), &after[4]);
            }
        }
    }

    #[test]
    fn empty_endpoint_list_has_no_owner() {
        assert!(owner("k", &[]).is_none());
    }
}
