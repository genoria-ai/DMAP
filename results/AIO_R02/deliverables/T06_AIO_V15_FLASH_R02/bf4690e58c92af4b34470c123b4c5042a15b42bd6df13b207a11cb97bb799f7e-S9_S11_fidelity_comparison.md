# S9/S11 Fidelity Comparison

## Software-predicted fidelity ranking

| Rank | Pool | Predicted fidelity |
|---:|---|---:|
| 1 | Redesigned five-target pool | 0.9886426386101271 |
| 2 | Initial 300-nt pool | 0.6812871814603849 |
| 3 | Initial 230-nt pool | 0.31139347318495175 |

## Experimental observation

- Measured expected-size colony-PCR rate: 0.9375 (30/32 colonies).
- This is an experimental endpoint, not a software-predicted fidelity value.

## Narrative
The ordering rationale is direct numeric comparison of the supplied predicted_fidelity fields: redesigned five-target > initial 300-nt > initial 230-nt. The colony-PCR rate is reported separately because it measures observed expected-size clones experimentally and should not be mixed with software predictions.