from typing import Optional, Union
from sumit_sdk.base_task import BaseTask, TaskOperations


class ProfilesApi(BaseTask):
    pass

    def _set_op(self):
        self._operation = TaskOperations.PROFILE

    def build_request(self, customer: str, profile: str, names: Optional[list] = None, return_only_text: bool = False,
                      language: str = 'he-IL', input_blob_path: Optional[str] = None,
                      output_blob_path: Optional[str] = None, bucket_name: Optional[str] = None,
                      callback: Optional[str] = None, callback_payload: Optional[dict] = None):
        """
        Build the request payload for running a customer profile on a file in the storage.

        Args:
            - customer (str): the customer identifier the profile belongs to.
            - profile (str): the name of the profile to run.
            - names (list[str]): optional list of rubrics (sections) to return in the result. A rubric that is not defined in the profile
              is still returned, but it is generated with a generic prompt in which the AI tries to infer what the user meant by its name.
              If omitted, all the rubrics defined in the profile are returned.
            - return_only_text (bool): whether to return only the text of the result. Default is False.
            - language (str): language and country code of the file. e.g. en-US (English - United States), he-IL (Hebrew - Israel). ISO-639 and ISO-3166. Default is he-IL.
            - input_blob_path (str): the input file location on the storage. Must upload the file to storage, use sumit_sdk.storage
            - output_blob_path (str): the output file location on the storage. The result will be stored here.
            - bucket_name (str): optional name of the bucket that contains the input file. Sent as `input_bucket`.
            - callback (str): optional URL to call when the task is done. Must be a valid public HTTPS URL.
            - callback_payload (dict): optional custom data to send with the callback.

        Returns:
            dict: the request payload, to be passed to `execute()`. Optional parameters that are None are omitted,
            except `input_blob_path` and `output_blob_path`, which are always included.
        """
        request = {
            "customer": customer,
            "profile": profile,
            'input_blob_path': input_blob_path,
            'output_blob_path': output_blob_path,
            "language": language,
        }
        optional_params = {
            'input_bucket': bucket_name,
            "names": names,
            "return_only_text": return_only_text or False,
            'callback': callback,
            'callback_payload': callback_payload
        }

        request.update({k: v for k, v in optional_params.items() if v is not None})

        return request