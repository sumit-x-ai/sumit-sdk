import time

from sumit_sdk.api import APIClient
from sumit_sdk.profiles_api import ProfilesApi
from sumit_sdk.storage import Storage


# initialize API
api = APIClient("api-sa-prod.json")  # create client
profiles = ProfilesApi(api)
storage = Storage(api)

customer = "<CUSTOMER>"  # The customer the profile belongs to.
profile = "<PROFILE_NAME>"  # The name of the profile to run.
language = "he-IL"  # The language of the file.

local_filename = "<PATH_TO_LOCAL_FILE>"  # The local file to run the profile on.
input_blob_path = "profile_input.json"  # The path + the name of the file that will appear in the storage.
output_blob_path = "profile_result.json"  # The path + the name of the file that the result will be saved to in the storage.

# upload the file to storage. can be skipped if the file is already there
res = storage.upload(input_blob_path, local_filename)
print(res)

payload = profiles.build_request(
    customer=customer,
    profile=profile,
    language=language,
    input_blob_path=input_blob_path,
    output_blob_path=output_blob_path,
    # names=["<RUBRIC_1>", "<RUBRIC_2>"],  # return only these rubrics. without it, all the rubrics of the profile are returned.
    #                                      # a rubric that is not in the profile is generated with a generic prompt.
    # return_only_text=True,  # return only the text of the result
    # callback="https://<YOUR_PUBLIC_URL>",  # get notified when the task is done
    # callback_payload={"my_id": "123"},  # custom data to send with the callback
)
res = profiles.execute(payload)
print(res)

# wait for the profile to finish.
# usually should use callback to get notified, but for this example we will just wait until the file is ready
result = None
for i in range(10):
    time.sleep(10)
    try:
        result = storage.download_as_json(output_blob_path)
    except Exception:
        pass  # the file is not ready yet
    if result:
        break

if result:
    print(result)
else:
    print("the result is not ready, check the response above for errors")
