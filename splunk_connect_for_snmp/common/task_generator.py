import os
from urllib.parse import quote

from celery import Celery, chain, group, signature
from celery.schedules import schedule

CHAIN_OF_TASKS_EXPIRY_TIME = int(os.getenv("CHAIN_OF_TASKS_EXPIRY_TIME", "60"))


class TaskGenerator:
    def __init__(
        self,
        target: str,
        schedule_period: int,
        app: Celery,
        host_group=None,
    ):
        self.target = target
        self.schedule_period = schedule_period
        self.app = app
        self.group = host_group

    def generate_task_definition(self):
        task_definition = {
            "target": self.target,
            "args": [],
            "kwargs": {"address": self.target},
            "schedule": schedule(self.schedule_period),
            "enabled": True,
            "app": self.app,
        }
        if self.group:
            task_definition["kwargs"]["group"] = self.group
        return task_definition


class WalkTaskGenerator(TaskGenerator):
    WALK_CHAIN_OF_TASKS = {
        "expires": CHAIN_OF_TASKS_EXPIRY_TIME,
        "link": chain(
            signature("splunk_connect_for_snmp.enrich.tasks.enrich")
            .set(queue="poll")
            .set(priority=4),
            group(
                signature(
                    "splunk_connect_for_snmp.inventory.tasks.inventory_setup_poller"
                )
                .set(queue="poll")
                .set(priority=3),
                chain(
                    signature("splunk_connect_for_snmp.splunk.tasks.prepare")
                    .set(queue="send")
                    .set(priority=1),
                    signature("splunk_connect_for_snmp.splunk.tasks.send")
                    .set(queue="send")
                    .set(priority=0),
                ),
            ),
        ),
    }

    def __init__(
        self,
        target,
        schedule_period,
        app,
        host_group,
        profile,
    ):
        super().__init__(target, schedule_period, app, host_group)
        self.profile = profile

    def generate_task_definition(self):
        task_data = super().generate_task_definition()
        name = f"sc4snmp;{self.target};walk"
        task_data["name"] = name
        task_data["task"] = "splunk_connect_for_snmp.snmp.tasks.walk"
        task_data["options"] = self.WALK_CHAIN_OF_TASKS
        task_data["run_immediately"] = True
        walk_kwargs = {
            "profile": self.profile,
            "chain_of_tasks_expiry_time": CHAIN_OF_TASKS_EXPIRY_TIME,
        }
        task_data["kwargs"].update(walk_kwargs)
        return task_data


class PollTaskGenerator(TaskGenerator):
    def __init__(
        self,
        target,
        schedule_period,
        app,
        host_group,
        profiles,
        chain_of_tasks_expiry_time,
        *,
        subgroup=None,
    ):
        super().__init__(target, schedule_period, app, host_group)
        self.profiles = profiles
        self.subgroup = subgroup
        self.POLL_CHAIN_OF_TASKS = {
            "expires": chain_of_tasks_expiry_time,
            "link": chain(
                signature("splunk_connect_for_snmp.enrich.tasks.enrich")
                .set(queue="poll")
                .set(priority=4),
                chain(
                    signature("splunk_connect_for_snmp.splunk.tasks.prepare")
                    .set(queue="send")
                    .set(priority=1),
                    signature("splunk_connect_for_snmp.splunk.tasks.send")
                    .set(queue="send")
                    .set(priority=0),
                ),
            ),
        }

    def generate_task_definition(self):
        task_data = super().generate_task_definition()
        task_data["name"] = f"sc4snmp;{self.target};{self.schedule_period};poll"
        if self.subgroup is not None:
            task_data["name"] += f";{quote(self.subgroup, safe='')}"
        task_data["task"] = "splunk_connect_for_snmp.snmp.tasks.poll"
        task_data["options"] = self.POLL_CHAIN_OF_TASKS
        task_data["run_immediately"] = self.run_immediately
        poll_kwargs = {
            "profiles": list(self.profiles),
            "frequency": self.schedule_period,
            "priority": 2,
        }
        task_data["kwargs"].update(poll_kwargs)
        return task_data

    @property
    def run_immediately(self):
        if self.schedule_period > 300:
            return True
        return False


class DiscoveryTaskGenerator(TaskGenerator):
    def __init__(self, discovery_record, app):
        super().__init__(
            target=discovery_record.network_address,
            schedule_period=discovery_record.frequency,
            app=app,
        )
        self.discovery_record = discovery_record
        self.discovery_name = discovery_record.discovery_name
        self.DISCOVERY_CHAIN_OF_TASK = {
            "queue": "discovery",
            "expires": CHAIN_OF_TASKS_EXPIRY_TIME,
        }

    def generate_task_definition(self):
        task_data = super().generate_task_definition()
        name = f"sc4snmp;{self.discovery_name};discovery"
        task_data["name"] = name
        task_data["task"] = "splunk_connect_for_snmp.discovery.tasks.discovery"
        task_data["run_immediately"] = True
        task_data["options"] = self.DISCOVERY_CHAIN_OF_TASK
        task_data["kwargs"] = self.discovery_record.dict()
        return task_data
