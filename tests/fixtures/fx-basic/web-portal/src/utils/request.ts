import axios from 'axios'
import axiosRetry from 'axios-retry'

const service = axios.create({
  baseURL: '/api',
  timeout: 10000
})

axiosRetry(service, {
  retries: 1
})

export default service
