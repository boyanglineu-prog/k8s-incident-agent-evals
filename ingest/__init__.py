"""Ingest API: receives Alertmanager webhooks and queues investigation jobs.

It validates, filters, dedupes and enqueues, and replies at once. It never
calls the model or the cluster; workers do the investigation.
"""
