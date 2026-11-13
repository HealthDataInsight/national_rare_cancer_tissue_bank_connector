---
nav_order: 1
parent: Decision Records
status: accepted
date: 2026-11-13
---
# Adopt the MIT Licence

## Context and Problem Statement

The National Rare Cancer Tissue Bank Connector is published as open source, maintained by [Health Data Insight CIC](https://github.com/HealthDataInsight).
To let others use, modify and redistribute the code with legal certainty, the project needs an explicit licence.
Which open source licence should the project adopt?

## Decision Drivers

* Permissive terms so the connector can be reused and integrated freely by partners and the wider community.
* Wide recognition and legal clarity, with minimal obligations on downstream users.
* Low maintenance overhead and broad compatibility with other open source licences.

## Considered Options

* [MIT Licence](https://opensource.org/license/mit)
* [Apache Licence 2.0](https://opensource.org/license/apache-2-0)
* [GNU General Public Licence v3.0 (GPL-3.0)](https://opensource.org/license/gpl-3-0)

## Decision Outcome

Chosen option: "MIT Licence", because it is permissive, short, widely understood and imposes the fewest obligations on people reusing the connector, while still preserving the copyright and warranty notices.

### Consequences

* Good, because the connector can be reused, modified and redistributed — including in proprietary work — with minimal friction.
* Good, because the MIT Licence is recognised automatically by GitHub and common tooling, giving contributors and users immediate clarity.
* Neutral, because the MIT Licence provides no explicit patent grant; Apache 2.0 would, but that protection is not required for this project.
* Bad, because the permissive terms do not require downstream changes to remain open source.

## Pros and Cons of the Options

### MIT Licence

* Good, because it is short, simple and well understood.
* Good, because it is highly permissive and compatible with most other licences.
* Neutral, because it offers no explicit patent grant.

### Apache Licence 2.0

* Good, because it includes an explicit patent grant and contributor terms.
* Bad, because it is longer and imposes additional notice requirements that are unnecessary for this project.

### GNU General Public Licence v3.0

* Good, because it keeps derivative works open source (copyleft).
* Bad, because the copyleft obligations limit reuse in proprietary or differently licensed work, which conflicts with the goal of frictionless adoption.

## More Information

The full, unmodified MIT Licence text is held in the [`LICENSE`](../../LICENSE) file at the root of the repository, with copyright attributed to Health Data Insight CIC.
