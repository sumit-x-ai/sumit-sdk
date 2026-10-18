from sumit_sdk.api import APIClient    # API core client
from sumit_sdk.storage import Storage  # to upload files from local machine to our bucket
from sumit_sdk.transcript import Transcript, SupportedModels, SupportedDiarization

# initialize API
api = APIClient("/home/kobi/sumit/local/api-sa-kobi-dev.json", env="https://api.sumit-labs-dev.com", onprem=True)  # create client
transcripter = Transcript(api)
transcripter._API_VERSION = 'routing'
# upload file to storage
local_filename = "/home/kobi/sumit/local/a/47248.wav"
remote_filename = "temp/46.wav"
output_filename = f"{remote_filename}.json"  # nested result format. group by speakers of subtitles
flat_output_filename = f"{remote_filename}_flat.json"  # flat result format. optional

storage = Storage(api)
res = storage.upload(remote_filename, local_filename)
print(res)

config = transcripter.build_request("7dbfd1b3fb251288047b4a16806ef547/" + remote_filename, "7dbfd1b3fb251288047b4a16806ef547/" + output_filename, 
    language='he-IL', model="he_gen_v5", 
    flat_output_path="7dbfd1b3fb251288047b4a16806ef547/" + flat_output_filename, #diarize=True, group_by_speaker=True,
    # multichannel_diarize=True, group_by_speaker=True,  # set true to diarize speakers based on audio channels
    diarize=SupportedDiarization.UNSUPERVISED, min_speakers=2, max_speakers=4, group_by_speaker=True,  # use unsupervised speaker diarization
    )
config['bucket_name'] = 'sumit-archive-uploads-dev'

ret = transcripter.execute(config)
print(ret)
if ret['success']:
    task_id = ret['response']['job_id']
    status = transcripter.get_task_status(task_id)
    print(status)
    print("wait until finish...")
    ret = transcripter.wait_for_task(task_id)
    print("done", ret)
    res = storage.download_as_json(output_filename)
    print(res)
else:
    print("transcript execution failed")

