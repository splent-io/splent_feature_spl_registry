from locust import HttpUser, TaskSet, task
from splent_framework.environment.host import get_host_for_locust_testing


class SplentFeatureSplRegistryBehavior(TaskSet):
    def on_start(self):
        self.index()

    @task
    def index(self):
        response = self.client.get("/splent_feature_spl_registry")

        if response.status_code != 200:
            print(f"SplentFeatureSplRegistry index failed: {response.status_code}")


class SplentFeatureSplRegistryUser(HttpUser):
    tasks = [SplentFeatureSplRegistryBehavior]
    min_wait = 5000
    max_wait = 9000
    host = get_host_for_locust_testing()
