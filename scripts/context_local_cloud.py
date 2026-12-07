"""Use the existing private project login without exporting credentials."""
import requests
from context_cloud_common import Cloud


class Session:
    def __init__(self, bucket):
        from stage_full_parcel_run import Storage

        self.store = Storage(bucket)
    def request(self,method,url,**kwargs):
        headers=kwargs.pop('headers',{})
        return self.store.authorized(lambda auth:requests.request(method,url,headers={**headers,**auth},**kwargs))
    def post(self,url,**kwargs):return self.request('POST',url,**kwargs)


class LocalCloud(Cloud):
    def __init__(self, bucket):
        # The research workspace can reuse its existing gcloud login. Public
        # checkouts read the same objects with Google Application Default Credentials.
        try:
            self.session = Session(bucket)
        except ModuleNotFoundError as exc:
            if exc.name != "stage_full_parcel_run":
                raise
            super().__init__(bucket)
        else:
            self.bucket = bucket
