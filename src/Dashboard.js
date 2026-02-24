import VideoControls from "./VideoControls";
import CrowdChart from "./CrowdChart";

export default function Dashboard(){
  return (
    <>
      <VideoControls />
      <CrowdChart />
      <a href="http://localhost:5000/download_csv">
        <button>Download CSV</button>
      </a>
    </>
  );
}