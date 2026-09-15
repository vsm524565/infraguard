# InfraGuard Agent Enrollment

## Purpose

Agent enrollment establishes a trusted relationship between an
InfraGuard Agent and the central InfraGuard Master.

Enrollment is a controlled administrative operation.

The Agent must complete enrollment before participating in normal
authenticated communication with the Master.

---

## Identity vs Enrollment vs Authentication

These are separate concepts.

### Identity

Answers:

> Which Agent is this?

The primary identity is:

```text
agent_id
